from collections import defaultdict

from odoo import api, fields, models


class AccountJournal(models.Model):
    _inherit = "account.journal"

    bmd_symbol = fields.Char(
        string="BMD booking symbol",
        help="Buchungssymbol in BMD NTCS (e.g. ER, AR, BK, KA). Empty: the export reports the journal as unmapped.",
    )
    bmd_mappe = fields.Char(
        string="BMD Fibu folder",
        help="Fibu-Mappe in BMD NTCS the bookings of this journal are imported into.",
    )

    def _bmd_symbol(self):
        self.ensure_one()
        return (self.bmd_symbol or "").strip()

    @api.model
    def _bmd_usage(self, company, date_from=False, date_to=False):
        """Journals with posted entries in the period: {journal: {"moves": int, "lines": int}}."""
        domain = [("parent_state", "=", "posted"), ("company_id", "=", company.id)]
        if date_from:
            domain.append(("date", ">=", date_from))
        if date_to:
            domain.append(("date", "<=", date_to))
        rows = self.env["account.move.line"].sudo().with_context(active_test=False)._read_group(
            domain, ["journal_id"], ["__count", "move_id:count_distinct"])
        usage = defaultdict(dict)
        for journal, lines, moves in rows:
            usage[journal] = {"moves": moves, "lines": lines}
        return usage

    @api.model
    def _bmd_unmapped(self, company, date_from=False, date_to=False):
        """Journals with posted entries in the period that have no BMD booking symbol."""
        usage = self._bmd_usage(company, date_from, date_to)
        return self.browse([j.id for j in usage if not j._bmd_symbol()]).sorted("sequence")
