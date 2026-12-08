from odoo import api, fields, models
from odoo.exceptions import UserError

from ..tools.constants import PERSONAL_TYPES


class BmdAccountCheck(models.TransientModel):
    _name = "bmd.account.check"
    _description = "BMD personal account check"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    threshold = fields.Integer(
        string="Collective account threshold (partners)", default=10,
        help="An account used by at least this many partners counts as collective.")
    line_ids = fields.One2many("bmd.account.check.line", "check_id", string="Findings")
    line_count = fields.Integer(compute="_compute_line_count")
    result_note = fields.Char(string="Result", readonly=True)

    @api.depends("company_id")
    def _compute_display_name(self):
        for check in self:
            check.display_name = self.env._("Personal account check %s", check.company_id.name or "")

    def _check_company(self):
        if self.company_id not in self.env.companies:
            raise UserError(self.env._("Select the company in the company switcher first."))

    @api.depends("line_ids")
    def _compute_line_count(self):
        for check in self:
            check.line_count = len(check.line_ids)

    def _get_action(self):
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_detect_collective(self):
        """Flag accounts that hold the postings of many partners. Changes only the flag."""
        self.ensure_one()
        self._check_company()
        rows = self.env["account.move.line"].sudo()._read_group(
            [("parent_state", "=", "posted"), ("company_id", "=", self.company_id.id),
             ("account_id.account_type", "in", PERSONAL_TYPES), ("partner_id", "!=", False)],
            ["account_id"], ["partner_id:count_distinct"])
        flagged = self.env["account.account"]
        for account, partners in rows:
            if partners >= self.threshold and not account.bmd_collective:
                flagged |= account
        flagged.sudo().write({"bmd_collective": True})
        self.action_check()
        if flagged:
            self.result_note = self.env._(
                "%(count)s accounts are now flagged as collective accounts: %(accounts)s.",
                count=len(flagged), accounts=", ".join(flagged.mapped("display_name")))
        else:
            self.result_note = self.env._(
                "No account is used by %(threshold)s or more partners that is not flagged already.",
                threshold=self.threshold)
        return True

    def action_check(self):
        """List every partner that has posted amounts on a collective account."""
        self.ensure_one()
        self._check_company()
        self.line_ids.unlink()
        self.result_note = False
        Partner = self.env["res.partner"]
        vals = []
        for account_type in PERSONAL_TYPES:
            collective = Partner._bmd_collective_accounts(self.company_id, account_type)
            if not collective:
                continue
            field = "property_account_receivable_id" if account_type == "asset_receivable" else "property_account_payable_id"
            rows = self.env["account.move.line"].sudo()._read_group(
                [("parent_state", "=", "posted"), ("company_id", "=", self.company_id.id),
                 ("account_id", "in", collective.ids), ("partner_id", "!=", False)],
                ["partner_id", "account_id"],
                ["__count", "balance:sum", "amount_residual:sum"])
            for partner, account, count, balance, residual in rows:
                current = partner.with_company(self.company_id).sudo()[field]
                vals.append({
                    "check_id": self.id,
                    "partner_id": partner.id,
                    "account_id": account.id,
                    "account_type": account_type,
                    "move_line_count": count,
                    "balance": balance,
                    "residual": residual,
                    "personal_account_id": current.id if current and current not in collective else False,
                })
        self.env["bmd.account.check.line"].create(vals)
        return True


class BmdAccountCheckLine(models.TransientModel):
    _name = "bmd.account.check.line"
    _description = "BMD personal account check finding"
    _order = "move_line_count desc"

    check_id = fields.Many2one("bmd.account.check", required=True, ondelete="cascade")
    company_currency_id = fields.Many2one(related="check_id.company_id.currency_id")
    partner_id = fields.Many2one("res.partner", string="Partner")
    account_id = fields.Many2one("account.account", string="Collective account")
    account_type = fields.Selection(
        [("asset_receivable", "Receivable"), ("liability_payable", "Payable")], string="Type")
    move_line_count = fields.Integer(string="Lines")
    balance = fields.Monetary(currency_field="company_currency_id")
    residual = fields.Monetary(string="Open amount", currency_field="company_currency_id")
    personal_account_id = fields.Many2one(
        "account.account", string="Personal account",
        help="Account the partner is set to now. Empty: the partner has none and new postings "
             "fall on the collective account.")
