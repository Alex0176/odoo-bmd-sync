from odoo import api, fields, models
from odoo.exceptions import UserError


class BmdMappingCheck(models.TransientModel):
    _name = "bmd.mapping.check"
    _description = "BMD mapping check"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    date_from = fields.Date(
        string="From", required=True, default=lambda self: fields.Date.today().replace(month=1, day=1))
    date_to = fields.Date(string="To", required=True, default=fields.Date.today)
    tax_line_ids = fields.One2many("bmd.mapping.check.tax", "check_id", string="Taxes")
    journal_line_ids = fields.One2many("bmd.mapping.check.journal", "check_id", string="Journals")
    unmapped_count = fields.Integer(string="Unmapped taxes and journals", compute="_compute_unmapped_count")
    warnings = fields.Text(readonly=True)

    @api.depends("company_id", "date_from", "date_to")
    def _compute_display_name(self):
        for check in self:
            check.display_name = self.env._(
                "BMD mapping check %(company)s %(start)s - %(end)s",
                company=check.company_id.name or "", start=check.date_from or "", end=check.date_to or "")

    @api.depends("tax_line_ids.bmd_steuercode", "journal_line_ids.bmd_symbol")
    def _compute_unmapped_count(self):
        for check in self:
            check.unmapped_count = (
                len(check.tax_line_ids.filtered(lambda l: not (l.bmd_steuercode or "").strip()))
                + len(check.journal_line_ids.filtered(lambda l: not (l.bmd_symbol or "").strip())))

    def _check_company(self):
        if self.company_id not in self.env.companies:
            raise UserError(self.env._("Select the company in the company switcher first."))
        if self.date_from > self.date_to:
            raise UserError(self.env._("The start date must not be after the end date."))

    def action_check(self):
        """Rebuild the lists from the taxes and journals used in the period."""
        self.ensure_one()
        self._check_company()
        self.tax_line_ids.unlink()
        self.journal_line_ids.unlink()
        Tax = self.env["account.tax"]
        conflicts = Tax._bmd_conflicts(self.company_id, self.date_from, self.date_to)
        conflicting = {tax.id for _code, taxes, _reason in conflicts for tax in taxes}
        used = [(tax, data) for tax, data in Tax._bmd_usage(self.company_id, self.date_from, self.date_to).items()
                if tax.amount_type != "group"]
        used.sort(key=lambda item: (item[0].type_tax_use, item[0].amount, item[0].name))
        tax_vals = [{
            "check_id": self.id,
            "tax_id": tax.id,
            "bmd_steuercode": tax.bmd_steuercode,
            "move_count": len(data["moves"]),
            "line_count": data["lines"],
            "conflict": tax.id in conflicting,
        } for tax, data in used]
        self.env["bmd.mapping.check.tax"].create(tax_vals)
        usage = self.env["account.journal"]._bmd_usage(self.company_id, self.date_from, self.date_to)
        journal_vals = [{
            "check_id": self.id,
            "journal_id": journal.id,
            "bmd_symbol": journal.bmd_symbol,
            "bmd_mappe": journal.bmd_mappe,
            "move_count": data["moves"],
            "line_count": data["lines"],
        } for journal, data in sorted(usage.items(), key=lambda item: (item[0].sequence, item[0].id))]
        self.env["bmd.mapping.check.journal"].create(journal_vals)
        self.warnings = "\n".join(
            self.env._(
                "Tax code %(code)s is assigned to taxes with %(reason)s: %(taxes)s",
                code=code, reason=reason, taxes=", ".join(
                    f"{tax.name} ({tax.amount:g}%, {tax.type_tax_use})" for tax in taxes))
            for code, taxes, reason in conflicts) or False
        return True

    def action_apply(self):
        """Write the edited codes and symbols back to the taxes and journals."""
        self.ensure_one()
        self._check_company()
        for line in self.tax_line_ids:
            code = (line.bmd_steuercode or "").strip()
            if line.tax_id.company_id == self.company_id and code != line.tax_id._bmd_code():
                line.tax_id.bmd_steuercode = code or False
        for line in self.journal_line_ids:
            symbol = (line.bmd_symbol or "").strip()
            folder = (line.bmd_mappe or "").strip()
            if line.journal_id.company_id != self.company_id:
                continue
            vals = {}
            if symbol != line.journal_id._bmd_symbol():
                vals["bmd_symbol"] = symbol or False
            if folder != (line.journal_id.bmd_mappe or "").strip():
                vals["bmd_mappe"] = folder or False
            if vals:
                line.journal_id.write(vals)
        return self.action_check()


class BmdMappingCheckTax(models.TransientModel):
    _name = "bmd.mapping.check.tax"
    _description = "BMD mapping check tax"
    _order = "id"

    check_id = fields.Many2one("bmd.mapping.check", required=True, ondelete="cascade")
    tax_id = fields.Many2one("account.tax", string="Tax", required=True, ondelete="cascade")
    type_tax_use = fields.Selection(related="tax_id.type_tax_use")
    amount_type = fields.Selection(related="tax_id.amount_type")
    amount = fields.Float(related="tax_id.amount", digits=(16, 4))
    bmd_steuercode = fields.Char(string="BMD tax code")
    move_count = fields.Integer(string="Entries")
    line_count = fields.Integer(string="Lines")
    conflict = fields.Boolean(
        string="Conflict", help="The code is also used by a tax with a different rate or use.")
    missing = fields.Boolean(compute="_compute_missing")

    @api.depends("bmd_steuercode")
    def _compute_missing(self):
        for line in self:
            line.missing = not (line.bmd_steuercode or "").strip()


class BmdMappingCheckJournal(models.TransientModel):
    _name = "bmd.mapping.check.journal"
    _description = "BMD mapping check journal"
    _order = "id"

    check_id = fields.Many2one("bmd.mapping.check", required=True, ondelete="cascade")
    journal_id = fields.Many2one("account.journal", string="Journal", required=True, ondelete="cascade")
    type = fields.Selection(related="journal_id.type")
    bmd_symbol = fields.Char(string="BMD booking symbol")
    bmd_mappe = fields.Char(string="BMD Fibu folder")
    move_count = fields.Integer(string="Entries")
    line_count = fields.Integer(string="Lines")
    missing = fields.Boolean(compute="_compute_missing")

    @api.depends("bmd_symbol")
    def _compute_missing(self):
        for line in self:
            line.missing = not (line.bmd_symbol or "").strip()
