import codecs
from datetime import date

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..tools.constants import DEFAULT_COLUMNS, KNOWN_COLUMNS, PERSONAL_TYPES


class ResCompany(models.Model):
    _inherit = "res.company"

    bmd_auto_accounts = fields.Boolean(
        string="Own account for every customer and supplier",
        default=True,
        help="On (default): every customer and supplier gets an own receivable/payable account when it is "
             "created or becomes a customer/supplier, when an entry is posted, and when the module is installed. "
             "Turn it off only if this company deliberately works with collective accounts.",
    )
    bmd_debitor_from = fields.Integer(string="Customer accounts from", default=200001)
    bmd_debitor_to = fields.Integer(string="Customer accounts to", default=209999)
    bmd_kreditor_from = fields.Integer(string="Supplier accounts from", default=330001)
    bmd_kreditor_to = fields.Integer(string="Supplier accounts to", default=336999)

    bmd_booking_columns = fields.Char(
        string="Booking file columns", default=DEFAULT_COLUMNS,
        help="Comma separated column keys in file order. 'key:Header' sets a header that differs from the key. "
             "Keys: %s." % ", ".join(KNOWN_COLUMNS))
    bmd_booking_delimiter = fields.Char(string="Booking file delimiter", default=";")
    bmd_booking_encoding = fields.Char(string="Booking file encoding", default="utf-8-sig")
    bmd_booking_date_format = fields.Char(
        string="Booking file date format", default="%d.%m.%Y",
        help="Python strftime pattern, e.g. %d.%m.%Y or %Y%m%d.")
    bmd_booking_decimal_sep = fields.Char(string="Booking file decimal separator", default=",")
    bmd_tax_mode = fields.Selection(
        [("gross", "Gross amount with tax code (tax lines are folded in)"),
         ("lines", "Every journal item as its own row (no tax code)")],
        string="Tax handling", default="gross", required=True,
        help="Gross: one row per account pair with the gross amount and the BMD tax code, BMD books the tax itself. "
             "Lines: the Odoo tax lines are exported like any other account, no tax code is written.")
    bmd_amount_mode = fields.Selection(
        [("bc", "Positive amount, debit/credit code in its own column"),
         ("signed", "Debit positive, credit negative (code column kept)")],
        string="Amount sign", default="bc", required=True)
    bmd_belegnr_mode = fields.Selection(
        [("name", "Full entry number"), ("digits", "Last group of digits of the entry number")],
        string="Document number", default="name", required=True)

    def _bmd_booking_column_spec(self):
        """Return [(key, header)] of the configured booking file columns."""
        self.ensure_one()
        spec = []
        for item in (self.bmd_booking_columns or "").split(","):
            item = item.strip()
            if not item:
                continue
            key, _sep, header = item.partition(":")
            key = key.strip().lower()
            spec.append((key, header.strip() or key))
        return spec

    @api.constrains(
        "bmd_booking_columns", "bmd_booking_delimiter", "bmd_booking_encoding",
        "bmd_booking_date_format", "bmd_booking_decimal_sep", "bmd_amount_mode")
    def _check_bmd_booking_settings(self):
        for company in self:
            spec = company._bmd_booking_column_spec()
            keys = [key for key, _header in spec]
            headers = [header for _key, header in spec]
            unknown = [key for key in keys if key not in KNOWN_COLUMNS]
            if unknown:
                raise ValidationError(self.env._(
                    "Unknown booking file column(s): %(columns)s.", columns=", ".join(unknown)))
            if len(set(keys)) != len(keys) or len(set(headers)) != len(headers):
                raise ValidationError(self.env._("Booking file columns and headers must be unique."))
            required = {"konto", "gkonto", "betrag"}
            if company.bmd_amount_mode == "bc":
                required.add("buchcode")
            missing = required - set(keys)
            if missing:
                raise ValidationError(self.env._(
                    "The booking file needs the column(s): %(columns)s.", columns=", ".join(sorted(missing))))
            if len(company.bmd_booking_delimiter or "") != 1:
                raise ValidationError(self.env._("The delimiter must be a single character."))
            if (company.bmd_booking_decimal_sep or "") not in (",", "."):
                raise ValidationError(self.env._("The decimal separator must be a comma or a dot."))
            if company.bmd_booking_delimiter == company.bmd_booking_decimal_sep:
                raise ValidationError(self.env._("Delimiter and decimal separator must differ."))
            try:
                codecs.lookup(company.bmd_booking_encoding or "")
                date(2000, 1, 31).strftime(company.bmd_booking_date_format or "")
            except (LookupError, ValueError):
                raise ValidationError(self.env._("Invalid encoding or date format for the booking file.")) from None

    @api.constrains("bmd_debitor_from", "bmd_debitor_to", "bmd_kreditor_from", "bmd_kreditor_to")
    def _check_bmd_ranges(self):
        for company in self:
            ranges = [
                (company.bmd_debitor_from, company.bmd_debitor_to),
                (company.bmd_kreditor_from, company.bmd_kreditor_to),
            ]
            for low, high in ranges:
                if low <= 0 or low > high:
                    raise ValidationError(self.env._("Invalid account number range %(low)s - %(high)s.", low=low, high=high))
            (d_low, d_high), (k_low, k_high) = ranges
            if d_low <= k_high and k_low <= d_high:
                raise ValidationError(self.env._("Customer and supplier account ranges must not overlap."))

    def _bmd_partner_roles(self):
        """Return {commercial partner id: set of account types} for customers and suppliers of this company.

        A partner is a customer/supplier by its rank (as the personal account export does) or because it
        has posted items on a receivable/payable account.
        """
        self.ensure_one()
        cr = self.env.cr
        self.env.flush_all()
        cr.execute("""
            SELECT id, customer_rank > 0, supplier_rank > 0
              FROM res_partner
             WHERE commercial_partner_id = id AND active
               AND (company_id IS NULL OR company_id = %s)
               AND (customer_rank > 0 OR supplier_rank > 0)
        """, (self.id,))
        roles = {}
        for partner_id, customer, supplier in cr.fetchall():
            roles[partner_id] = {t for t, flag in (("asset_receivable", customer), ("liability_payable", supplier)) if flag}
        cr.execute("""
            SELECT DISTINCT p.id, a.account_type
              FROM account_move_line l
              JOIN account_account a ON a.id = l.account_id
              JOIN res_partner lp ON lp.id = l.partner_id
              JOIN res_partner p ON p.id = lp.commercial_partner_id
             WHERE l.company_id = %s AND l.parent_state = 'posted'
               AND a.account_type IN ('asset_receivable', 'liability_payable')
               AND (p.company_id IS NULL OR p.company_id = %s)
        """, (self.id, self.id))
        for partner_id, account_type in cr.fetchall():
            roles.setdefault(partner_id, set()).add(account_type)
        return roles

    def _bmd_provision_personal_accounts(self, batch_size=200):
        """Give every existing customer and supplier its own account (stage A, idempotent).

        Partners that still have posted items on a collective account are left alone and counted:
        moving those items is the job of the migration assistant. Returns one stats dict per company id.
        """
        result = {}
        Partner = self.env["res.partner"].sudo().with_context(
            tracking_disable=True, mail_notrack=True, mail_create_nosubscribe=True,
            mail_auto_subscribe_no_notify=True, active_test=False)
        for company in self.filtered("bmd_auto_accounts"):
            stats = {"partners": 0, "created": 0, "existing": 0, "collective_postings": 0}
            roles = company._bmd_partner_roles()
            collective = {t: Partner._bmd_collective_accounts(company, t) for t in PERSONAL_TYPES}
            ids = sorted(roles)
            for start in range(0, len(ids), batch_size):
                for partner in Partner.browse(ids[start:start + batch_size]):
                    stats["partners"] += 1
                    for account_type in PERSONAL_TYPES:
                        if account_type not in roles[partner.id]:
                            continue
                        _account, status = partner._bmd_personal_account_status(
                            company, account_type, collective=collective[account_type])
                        key = {"created": "created", "collective": "collective_postings"}.get(status, "existing")
                        stats[key] += 1
                self.env.flush_all()
                self.env.invalidate_all()
            result[company.id] = stats
        return result

    def action_bmd_provision_accounts(self):
        self.ensure_one()
        if not self.bmd_auto_accounts:
            raise UserError(self.env._("Turn on 'Own account for every customer and supplier' first."))
        stats = self._bmd_provision_personal_accounts()[self.id]
        message = self.env._(
            "%(created)s accounts created, %(existing)s partners already had one, %(collective)s partners still have "
            "postings on a collective account (use the migration assistant).",
            created=stats["created"], existing=stats["existing"], collective=stats["collective_postings"])
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": self.env._("Personal accounts"), "message": message, "sticky": True, "type": "success"},
        }

    def action_bmd_open_migration(self):
        self.ensure_one()
        wizard = self.env["bmd.account.migrate"].create({"company_id": self.id})
        return wizard._get_action()

    def _bmd_range(self, account_type):
        self.ensure_one()
        if account_type == "asset_receivable":
            return self.bmd_debitor_from, self.bmd_debitor_to
        return self.bmd_kreditor_from, self.bmd_kreditor_to
