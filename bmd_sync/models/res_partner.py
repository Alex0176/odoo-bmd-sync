from odoo import api, models
from odoo.exceptions import UserError

# First key of the advisory lock that serialises account number assignment (second key: range start).
BMD_LOCK_NAMESPACE = 4711

PARTNER_FIELD = {
    "asset_receivable": "property_account_receivable_id",
    "liability_payable": "property_account_payable_id",
}


RANK_FIELD = {
    "asset_receivable": "customer_rank",
    "liability_payable": "supplier_rank",
}
PROVISION_TRIGGERS = {"parent_id", "is_company", "customer_rank", "supplier_rank", "active"}


class ResPartner(models.Model):
    _inherit = "res.partner"

    def _bmd_collective_accounts(self, company, account_type):
        """Accounts of this type that count as collective: flagged ones and the default of the company."""
        accounts = self.env["account.account"].sudo().with_company(company).search([
            ("account_type", "=", account_type),
            ("bmd_collective", "=", True),
        ])
        default = self.env["ir.default"].sudo()._get(
            "res.partner", PARTNER_FIELD[account_type], company_id=company.id)
        if default:
            accounts |= self.env["account.account"].sudo().browse(default)
        return accounts

    def _bmd_family_ids(self):
        """Ids of the commercial partner and of every contact below it (lines may sit on any of them)."""
        self.ensure_one()
        partner = self.commercial_partner_id
        return self.env["res.partner"].sudo().with_context(active_test=False).search(
            [("commercial_partner_id", "=", partner.id)]).ids

    def _bmd_personal_account(self, company, account_type, create=True):
        """Return the personal account of the commercial partner, creating it if allowed.

        Returns an empty recordset when the partner already has postings on a collective
        account: switching would split the open items over two accounts.
        """
        return self._bmd_personal_account_status(company, account_type, create=create)[0]

    def _bmd_personal_account_status(self, company, account_type, create=True, migrate=False, collective=None):
        """Like _bmd_personal_account, but also return how the account came about.

        Status: existing (already the partner's account), reused (taken over from its postings),
        created, collective (postings on a collective account block it), none (nothing to do).
        With migrate=True the collective postings do not block: the caller moves them afterwards.
        """
        self.ensure_one()
        Account = self.env["account.account"].sudo()
        partner = self.commercial_partner_id.sudo().with_company(company)
        field = PARTNER_FIELD[account_type]
        if collective is None:
            collective = partner._bmd_collective_accounts(company, account_type)
        current = partner[field]
        if current and current not in collective:
            return current, "existing"

        Line = self.env["account.move.line"].sudo()
        base = [
            ("partner_id", "in", partner._bmd_family_ids()),
            ("parent_state", "=", "posted"),
            ("company_id", "=", company.id),
            ("account_id.account_type", "=", account_type),
        ]
        if not migrate and Line.search_count(base + [("account_id", "in", collective.ids)], limit=1):
            return Account, "collective"
        used = Line._read_group(base + [("account_id", "not in", collective.ids)], ["account_id"], ["id:max"])
        if used:
            used.sort(key=lambda row: row[1], reverse=True)
            account = used[0][0]
            partner[field] = account
            return account, "reused"
        if not create:
            return Account, "none"
        account = Account.with_company(company).create({
            "name": partner.name or partner.display_name,
            "code": self._bmd_next_code(company, account_type),
            "account_type": account_type,
            "company_ids": [(6, 0, [company.id])],
        })
        partner[field] = account
        return account, "created"

    def _bmd_is_commercial(self):
        self.ensure_one()
        return self.active and self.commercial_partner_id == self

    def _bmd_provision_new(self):
        """Give customers and suppliers among these partners their own account in every company that wants it.

        Only commercial partners count (a company, or a person without parent). Contacts, invoice and
        delivery addresses below a parent use the account of the parent, and a partner that is neither
        customer nor supplier needs none: this keeps leads, addresses and portal sign-ups from using up
        account numbers. Idempotent.
        """
        partners = self.sudo().filtered(lambda p: p.id and p._bmd_is_commercial())
        if not partners:
            return
        companies = self.env["res.company"].sudo().search([("bmd_auto_accounts", "=", True)])
        if not companies:
            return
        partners = partners.with_context(
            tracking_disable=True, mail_notrack=True, mail_create_nosubscribe=True,
            mail_auto_subscribe_no_notify=True)
        for partner in partners:
            for company in companies:
                if partner.company_id and partner.company_id != company:
                    continue
                for account_type, rank in RANK_FIELD.items():
                    if partner[rank] > 0:
                        partner._bmd_personal_account(company, account_type)

    @api.model_create_multi
    def create(self, vals_list):
        partners = super().create(vals_list)
        if not self.env.context.get("bmd_no_personal_accounts"):
            partners._bmd_provision_new()
        return partners

    def write(self, vals):
        result = super().write(vals)
        # A partner becomes a commercial partner when its parent is removed or it turns into a company.
        if PROVISION_TRIGGERS & set(vals) and not self.env.context.get("bmd_no_personal_accounts"):
            self._bmd_provision_new()
        return result

    def _increase_rank(self, field, n=1):
        was_zero = self.filtered(lambda p: not p[field])
        result = super()._increase_rank(field, n)
        if was_zero and not self.env.context.get("bmd_no_personal_accounts"):
            was_zero.commercial_partner_id._bmd_provision_new()
        return result

    def _bmd_next_code(self, company, account_type):
        """Lowest free account number of the range. Chart accounts inside the range are skipped."""
        low, high = company._bmd_range(account_type)
        root = str(company.root_id.id)
        cr = self.env.cr
        # Serialise number assignment per range start; the lock is held until this transaction ends.
        cr.execute("SELECT pg_advisory_xact_lock(%s, %s)", (BMD_LOCK_NAMESPACE, low))
        query = """
            SELECT c FROM (
                SELECT CASE WHEN code ~ '^[0-9]{1,9}$' THEN code::bigint END AS c
                  FROM (SELECT code_store->>%s AS code FROM account_account) s
            ) t WHERE c BETWEEN %s AND %s
        """
        taken = set()
        # A fresh cursor sees accounts committed by transactions we waited for;
        # our own cursor sees accounts created earlier in this transaction.
        # Not during installation: the install transaction holds an exclusive lock on account_account
        # (new column), so a second connection would wait for it forever.
        if not self.env.context.get("bmd_install_hook"):
            with self.env.registry.cursor() as fresh:
                fresh.execute("SET LOCAL lock_timeout = '10s'")
                fresh.execute(query, (root, low, high))
                taken.update(row[0] for row in fresh.fetchall())
        cr.execute(query, (root, low, high))
        taken.update(row[0] for row in cr.fetchall())
        code = low
        while code in taken:
            code += 1
        if code > high:
            raise UserError(self.env._(
                "No free account number left in the range %(low)s - %(high)s.", low=low, high=high))
        return str(code)

    def action_bmd_check_accounts(self):
        wizard = self.env["bmd.account.check"].create({})
        wizard.action_check()
        return wizard._get_action()
