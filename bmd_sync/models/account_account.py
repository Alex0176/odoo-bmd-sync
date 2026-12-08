from odoo import fields, models


class AccountAccount(models.Model):
    _inherit = "account.account"

    bmd_collective = fields.Boolean(
        string="Collective account",
        help="Receivable/payable account that holds the balances of many partners. "
             "No amounts should be booked here for partners that have their own account.",
    )
