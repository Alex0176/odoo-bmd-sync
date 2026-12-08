from odoo import api, fields, models
from odoo.exceptions import UserError

from ..models.res_partner import PARTNER_FIELD
from ..tools.constants import PERSONAL_TYPES

QUIET = {
    "tracking_disable": True,
    "mail_notrack": True,
    "mail_create_nosubscribe": True,
    "mail_auto_subscribe_no_notify": True,
    "bmd_no_personal_accounts": True,
}


class BmdAccountMigrate(models.TransientModel):
    _name = "bmd.account.migrate"
    _description = "Migrate to personal accounts"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    stage = fields.Selection(
        [("a", "Stage A: give partners without postings on a collective account their own account"),
         ("b", "Stage B: stage A, and move the old postings of the other partners to their own account")],
        string="Stage", default="a", required=True)
    batch_size = fields.Integer(
        string="Partners per batch", default=100,
        help="Partner accounts handled by one click on Run next batch.")
    partner_ids = fields.Many2many(
        "res.partner", "bmd_migrate_partner_rel", "migrate_id", "partner_id", string="Only these partners",
        help="Leave empty for every customer and supplier. Fill it for a pilot run with a few partners.")
    confirm_stage_b = fields.Boolean(
        string="I confirm moving the old postings",
        help="Stage B changes the account of posted journal items. Confirm it only after your tax advisor "
             "agreed and after you have a backup and a trial balance from before.")
    state = fields.Selection([("draft", "Not analysed"), ("analysed", "Analysed")], default="draft")
    line_ids = fields.One2many("bmd.account.migrate.line", "migrate_id", string="Partners")
    result_note = fields.Text(string="Result", readonly=True)
    count_ready_a = fields.Integer(compute="_compute_counts")
    count_ready_b = fields.Integer(compute="_compute_counts")
    count_blocked = fields.Integer(compute="_compute_counts")
    count_done = fields.Integer(compute="_compute_counts")
    count_failed = fields.Integer(compute="_compute_counts")

    @api.depends("company_id")
    def _compute_display_name(self):
        for wizard in self:
            wizard.display_name = self.env._("Migrate to personal accounts %s", wizard.company_id.name or "")

    @api.depends("line_ids.state")
    def _compute_counts(self):
        for wizard in self:
            states = wizard.line_ids.mapped("state")
            for state in ("ready_a", "ready_b", "blocked", "done", "failed"):
                wizard["count_" + state] = states.count(state)

    def _get_action(self):
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
        }

    def _check_company(self):
        if self.company_id not in self.env.companies:
            raise UserError(self.env._("Select the company in the company switcher first."))

    @api.onchange("stage")
    def _onchange_stage(self):
        if self.stage != "b":
            self.confirm_stage_b = False

    def _lines_env(self):
        return self.env["account.move.line"].sudo().with_context(**QUIET)

    # Analysis ---------------------------------------------------------------------------------

    def _blockers(self, lines):
        """Reasons why the posted items cannot be moved without breaking something."""
        reasons = []
        posted = lines.filtered(lambda l: l.parent_state == "posted")
        moves = posted.move_id
        hashed = moves.filtered("inalterable_hash")
        if hashed:
            reasons.append(self.env._("hashed (unalterable) entries: %s", ", ".join(hashed[:5].mapped("name"))))
        locked = set()
        seen = {}
        for move in moves:
            key = (move.date, move.journal_id.type)
            if key not in seen:
                seen[key] = bool(move.company_id._get_lock_date_violations(
                    move.date, fiscalyear=True, sale=move.journal_id.type == "sale",
                    purchase=move.journal_id.type == "purchase", tax=False, hard=True))
            if seen[key]:
                locked.add(move.name)
        if locked:
            reasons.append(self.env._("entries in a locked period: %s", ", ".join(sorted(locked)[:5])))
        # Odoo re-checks the whole line on every write: a line that already breaks the rule (e.g. a
        # receivable line of an invoice without due date, left over from an import) cannot be moved.
        inconsistent = lines.filtered(lambda l: (
            (l.move_id.is_sale_document(include_receipts=True) and l.account_id.account_type in PERSONAL_TYPES
             and (l.display_type == "payment_term") != (l.account_id.account_type == "asset_receivable"))
            or (l.move_id.is_purchase_document(include_receipts=True) and l.account_id.account_type in PERSONAL_TYPES
                and (l.display_type == "payment_term") != (l.account_id.account_type == "liability_payable"))))
        if inconsistent:
            reasons.append(self.env._(
                "entries that already violate the receivable/payable rule of Odoo (no due date): %s",
                ", ".join(sorted(set(inconsistent.move_id.mapped("name")))[:5])))
        numbers = [n for n in set(posted.mapped("matching_number")) if n]
        if numbers:
            outside = self.env["account.move.line"].sudo().search([
                ("matching_number", "in", numbers), ("id", "not in", lines.ids)])
            if outside:
                reasons.append(self.env._(
                    "reconciled with %(count)s item(s) of other partners or accounts, e.g. %(example)s",
                    count=len(outside), example=outside[0].move_id.name))
        return reasons

    def _analyse(self, partner, account_type, collective):
        """Return what is to do for one commercial partner and account type, or None if nothing."""
        company = self.company_id
        partner = partner.sudo().with_company(company)
        current = partner[PARTNER_FIELD[account_type]]
        has_own = bool(current) and current not in collective
        lines = self._lines_env().search([
            ("partner_id", "in", partner._bmd_family_ids()),
            ("company_id", "=", company.id),
            ("account_id", "in", collective.ids),
            ("parent_state", "in", ("draft", "posted"))])
        posted = lines.filtered(lambda l: l.parent_state == "posted")
        result = {
            "partner": partner, "account_type": account_type, "lines": lines,
            "collective": lines.account_id, "target": current if has_own else current.browse(),
            "line_count": len(posted), "balance": sum(posted.mapped("balance")),
            "residual": sum(posted.mapped("amount_residual")), "reconciled": len(posted.filtered("matching_number")),
            "move_count": len(posted.move_id), "state": "ready_a", "reason": False,
        }
        if not posted:
            return None if has_own else result
        reasons = self._blockers(lines)
        result["state"] = "blocked" if reasons else "ready_b"
        result["reason"] = "; ".join(reasons) if reasons else False
        return result

    def _line_vals(self, info):
        return {
            "migrate_id": self.id,
            "partner_id": info["partner"].id,
            "account_type": info["account_type"],
            "collective_account_ids": [(6, 0, info["collective"].ids)],
            "target_account_id": info["target"].id,
            "move_line_count": info["line_count"],
            "move_count": info["move_count"],
            "balance": info["balance"],
            "residual": info["residual"],
            "reconciled_count": info["reconciled"],
            "state": info["state"],
            "reason": info["reason"],
        }

    def action_analyse(self):
        """Dry run: list what each stage would do. Changes nothing but this list."""
        self.ensure_one()
        self._check_company()
        self.line_ids.unlink()
        Partner = self.env["res.partner"].sudo().with_context(active_test=False)
        collective = {t: Partner._bmd_collective_accounts(self.company_id, t) for t in PERSONAL_TYPES}
        roles = self.company_id._bmd_partner_roles()
        if self.partner_ids:
            wanted = set(self.partner_ids.commercial_partner_id.ids)
            roles = {partner_id: types for partner_id, types in roles.items() if partner_id in wanted}
        vals = []
        for partner in Partner.browse(sorted(roles)):
            for account_type in PERSONAL_TYPES:
                if account_type not in roles[partner.id]:
                    continue
                info = self._analyse(partner, account_type, collective[account_type])
                if info:
                    vals.append(self._line_vals(info))
        self.env["bmd.account.migrate.line"].create(vals)
        self.state = "analysed"
        self.result_note = self.env._(
            "Dry run: nothing was changed. Stage A would create %(a)s accounts, stage B would additionally move the "
            "postings of %(b)s partner accounts, %(blocked)s are blocked (see the reason).",
            a=self.count_ready_a, b=self.count_ready_b, blocked=self.count_blocked)
        return self._get_action()

    # Execution --------------------------------------------------------------------------------

    def _type_totals(self):
        self.env.flush_all()
        self.env.cr.execute("""
            SELECT a.account_type, COUNT(*), COALESCE(SUM(l.balance), 0), COALESCE(SUM(l.amount_residual), 0)
              FROM account_move_line l JOIN account_account a ON a.id = l.account_id
             WHERE l.company_id = %s AND l.parent_state = 'posted' AND a.account_type IN %s
          GROUP BY a.account_type
        """, (self.company_id.id, tuple(PERSONAL_TYPES)))
        return {row[0]: tuple(row[1:]) for row in self.env.cr.fetchall()}

    @staticmethod
    def _fingerprint(lines):
        return (
            len(lines),
            round(sum(lines.mapped("balance")), 4),
            round(sum(lines.mapped("amount_residual")), 4),
            sorted((l.id, l.matching_number or "", l.full_reconcile_id.id) for l in lines),
        )

    def _move_lines(self, info, target):
        """Move all items of one partner and account type to its own account; verify nothing else changed."""
        lines = info["lines"]
        before = self._fingerprint(lines)
        old = {l.id: l.account_id.display_name for l in lines}
        lines.write({"account_id": target.id})
        lines.invalidate_recordset()
        after = self._fingerprint(lines)
        if before != after or lines.filtered(lambda l: l.account_id != target):
            raise UserError(self.env._(
                "Balance, open amount or reconciliation of %s changed by the move.", info["partner"].display_name))
        bodies = {}
        for move in lines.move_id:
            parts = sorted({"%s -> %s" % (old[l.id], target.display_name) for l in lines if l.move_id == move})
            bodies[move.id] = self.env._("BMD personal account migration: %s", "; ".join(parts))
        lines.move_id.sudo()._message_log_batch(bodies)
        info["partner"]._message_log(body=self.env._(
            "BMD personal account migration: %(count)s items on %(old)s moved to %(new)s.",
            count=len(lines), old=", ".join(info["collective"].mapped("display_name")), new=target.display_name))

    def _process(self, line):
        """Handle one list line in its own savepoint. Returns the new state and a reason."""
        info = self._analyse(line.partner_id, line.account_type, line.partner_id._bmd_collective_accounts(
            self.company_id, line.account_type))
        if info is None:
            return "done", self.env._("Nothing left to do.")
        if info["state"] == "blocked":
            return "blocked", info["reason"]
        partner = info["partner"]
        if info["state"] == "ready_b" and self.stage != "b":
            return "ready_b", False
        try:
            with self.env.cr.savepoint():
                account, status = partner._bmd_personal_account_status(
                    self.company_id, line.account_type, migrate=info["state"] == "ready_b")
                if info["state"] == "ready_b":
                    self._move_lines(info, account)
                elif status == "created":
                    partner._message_log(body=self.env._(
                        "BMD personal account %s created.", account.display_name))
        except UserError as error:
            return "failed", str(error)
        line.target_account_id = account
        if status == "created":
            return "done", self.env._("Account %s created.", account.display_name)
        return "done", self.env._("Account %s.", account.display_name)

    def action_run(self):
        """Process the next batch. Safe to repeat: finished partners are skipped, the rest is re-analysed."""
        self.ensure_one()
        self._check_company()
        if self.state != "analysed":
            raise UserError(self.env._("Run the dry run first."))
        if self.stage == "b" and not self.confirm_stage_b:
            raise UserError(self.env._("Stage B moves posted items. Tick the confirmation first."))
        self._run_batch()
        return self._get_action()

    def _run_batch(self):
        runnable = ("ready_a", "ready_b") if self.stage == "b" else ("ready_a",)
        todo = self.line_ids.filtered(lambda l: l.state in runnable)[:max(self.batch_size, 1)]
        totals_before = self._type_totals()
        counts = {}
        for line in todo.with_context(**QUIET):
            state, reason = self.with_context(**QUIET)._process(line)
            line.write({"state": state, "reason": reason})
            counts[state] = counts.get(state, 0) + 1
        if self._type_totals() != totals_before:
            raise UserError(self.env._(
                "Totals per account type changed. Nothing was saved; this is a bug, please report it."))
        self.result_note = self.env._(
            "Batch of %(total)s: %(counts)s. Totals per account type are unchanged. Remaining: %(a)s stage A, "
            "%(b)s stage B.",
            total=len(todo), counts=", ".join("%s %s" % (v, k) for k, v in sorted(counts.items())) or "-",
            a=self.count_ready_a, b=self.count_ready_b)
        return len(todo)

    def run_all(self, commit=False):
        """Run every batch (shell or cron use). With commit=True each batch is committed on its own."""
        self.ensure_one()
        self._check_company()
        if self.state != "analysed":
            self.action_analyse()
        if self.stage == "b" and not self.confirm_stage_b:
            raise UserError(self.env._("Stage B moves posted items. Tick the confirmation first."))
        while self._run_batch():
            if commit:
                self.env.cr.commit()
        return self.result_note


class BmdAccountMigrateLine(models.TransientModel):
    _name = "bmd.account.migrate.line"
    _description = "Migrate to personal accounts, line"
    _order = "partner_id, account_type"

    migrate_id = fields.Many2one("bmd.account.migrate", required=True, ondelete="cascade", index=True)
    partner_id = fields.Many2one("res.partner", required=True, ondelete="cascade")
    account_type = fields.Selection(
        [("asset_receivable", "Receivable"), ("liability_payable", "Payable")], required=True)
    collective_account_ids = fields.Many2many(
        "account.account", relation="bmd_migrate_line_collective_rel", string="Collective accounts")
    target_account_id = fields.Many2one("account.account", string="Own account")
    move_line_count = fields.Integer(string="Posted items")
    move_count = fields.Integer(string="Entries")
    balance = fields.Float(string="Balance")
    residual = fields.Float(string="Open amount")
    reconciled_count = fields.Integer(string="Reconciled items")
    state = fields.Selection(
        [("ready_a", "Stage A: create account"), ("ready_b", "Stage B: move postings"),
         ("blocked", "Blocked"), ("done", "Done"), ("failed", "Failed")], required=True)
    reason = fields.Text(string="Reason")
