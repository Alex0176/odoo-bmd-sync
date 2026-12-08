from collections import defaultdict

from odoo import api, fields, models


class AccountTax(models.Model):
    _inherit = "account.tax"

    bmd_steuercode = fields.Char(
        string="BMD tax code",
        help="Steuercode of this tax in BMD NTCS. Empty: the export reports the tax as unmapped.",
    )

    def _bmd_code(self):
        self.ensure_one()
        return (self.bmd_steuercode or "").strip()

    @api.model
    def _bmd_usage(self, company, date_from=False, date_to=False):
        """Taxes used on posted journal items of the period: {tax: {"moves": set, "lines": int}}.

        A group of taxes is replaced by its children, because only these carry a
        tax amount; the group itself never needs a code.
        """
        domain = [("parent_state", "=", "posted"), ("company_id", "=", company.id)]
        if date_from:
            domain.append(("date", ">=", date_from))
        if date_to:
            domain.append(("date", "<=", date_to))
        Line = self.env["account.move.line"].sudo().with_context(active_test=False)
        usage = defaultdict(lambda: {"moves": set(), "lines": 0})
        for field in ("tax_ids", "tax_line_id"):
            rows = Line._read_group(domain + [(field, "!=", False)], [field, "move_id"], ["__count"])
            for tax, move, count in rows:
                for used in (tax.children_tax_ids if tax.amount_type == "group" else tax):
                    usage[used]["moves"].add(move.id)
                    usage[used]["lines"] += count
        return usage

    @api.model
    def _bmd_unmapped(self, company, date_from=False, date_to=False):
        """Taxes used in the period that have no BMD tax code."""
        usage = self._bmd_usage(company, date_from, date_to)
        return self.browse([tax.id for tax in usage if not tax._bmd_code()]).sorted("sequence")

    @api.model
    def _bmd_conflicts(self, company, date_from=False, date_to=False):
        """Tax codes shared by taxes with a different rate or a different sale/purchase use.

        Considered are the active taxes of the company and the ones used in the period.
        Returns [(code, taxes, reason)]. The sign of the rate is ignored, since both
        legs of a reverse charge legitimately share one code.
        """
        candidates = self.sudo().with_context(active_test=False).search([
            ("company_id", "=", company.id), ("amount_type", "!=", "group"), ("bmd_steuercode", "!=", False),
            "|", ("active", "=", True), ("id", "in", [t.id for t in self._bmd_usage(company, date_from, date_to)]),
        ])
        by_code = defaultdict(lambda: self.browse())
        for tax in candidates:
            if tax._bmd_code():
                by_code[tax._bmd_code()] |= tax
        result = []
        for code, taxes in sorted(by_code.items()):
            reasons = []
            if len({(t.amount_type, abs(round(t.amount, 4))) for t in taxes}) > 1:
                reasons.append(self.env._("different rates"))
            if len({t.type_tax_use for t in taxes if t.type_tax_use != "none"}) > 1:
                reasons.append(self.env._("sales and purchase taxes"))
            if reasons:
                result.append((code, taxes, ", ".join(reasons)))
        return result
