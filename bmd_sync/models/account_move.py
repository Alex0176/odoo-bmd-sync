from odoo import api, fields, models
from odoo.exceptions import AccessError

from ..tools.constants import PERSONAL_TYPES

EXPORT_MARK_FIELDS = ("bmd_export_id", "bmd_export_date")


class AccountMove(models.Model):
    _inherit = "account.move"

    bmd_export_id = fields.Many2one(
        "bmd.export", string="BMD export", copy=False, readonly=True, index="btree_not_null",
        ondelete="restrict",
        help="Booking export that contains this entry. An entry belongs to at most one export.")
    bmd_export_date = fields.Date(string="BMD export date", copy=False, readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su and any(name in vals for vals in vals_list for name in EXPORT_MARK_FIELDS):
            raise AccessError(self.env._("The BMD export mark is set by the export only."))
        return super().create(vals_list)

    def write(self, vals):
        # readonly=True is a view attribute only; without this guard the ORM could reset the mark and
        # let an entry be exported twice. The export and its revert write the mark with sudo().
        if not self.env.su and any(name in vals for name in EXPORT_MARK_FIELDS):
            raise AccessError(self.env._("The BMD export mark is set by the export only."))
        return super().write(vals)

    def button_draft(self):
        exported = self.filtered("bmd_export_id")
        result = super().button_draft()
        for move in exported:
            move._message_log(body=self.env._(
                "This entry belongs to the BMD export %(export)s. If it is changed and posted again it "
                "is not exported again: correct it in BMD as well.", export=move.bmd_export_id.display_name))
        return result

    def _post(self, soft=True):
        self._bmd_assign_personal_accounts()
        return super()._post(soft=soft)

    def _bmd_assign_personal_accounts(self):
        for move in self.filtered(lambda m: m.state == "draft" and m.company_id.bmd_auto_accounts):
            company = move.company_id
            lines = move.line_ids.filtered(
                lambda l: l.account_id.account_type in PERSONAL_TYPES and l.partner_id)
            blocked = self.env["res.partner"]
            for line in lines:
                account_type = line.account_id.account_type
                partner = line.partner_id.commercial_partner_id
                collective = partner._bmd_collective_accounts(company, account_type)
                if line.account_id not in collective:
                    continue
                account, status = partner._bmd_personal_account_status(
                    company, account_type, collective=collective)
                if account:
                    line.account_id = account
                elif status == "collective":
                    blocked |= partner
            if blocked:
                move._message_log(body=self.env._(
                    "%(partners)s still has older postings on a collective account, so this entry stays on it. "
                    "Move the old postings with the migration assistant (Accounting > Configuration > "
                    "BMD migrate to personal accounts).", partners=", ".join(blocked.mapped("display_name"))))
