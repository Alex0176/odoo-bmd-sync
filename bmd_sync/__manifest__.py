{
    "name": "BMD Sync",
    "summary": "Export of postings and personal accounts from Odoo to BMD NTCS (Austria), with checks and a revertible export mark",
    "description": """
BMD Sync
========
Prepares the data exchange between Odoo Community and BMD NTCS:

* an own receivable/payable account (personal account) for every customer and supplier, always:
  on creation, on posting and on installation, plus an assistant that moves old postings off the
  collective accounts and a check against collective accounts,
* a mapping check for taxes (tax code), journals (booking symbol, folder) and accounts,
* a checked, revertible export of customers and suppliers (personal accounts),
* a checked, revertible export of posted entries as a booking file.

The import format of BMD is not publicly documented. Columns, delimiter, encoding, date and number
formats are therefore configurable per company. Verify the result with your tax advisor
before the first productive import.
""",
    "version": "19.0.1.0.0",
    "category": "Accounting/Localizations",
    "author": "Biricon IT Services GmbH",
    "website": "https://github.com/Alex0176/Odoo-bmd-Sync",
    "license": "LGPL-3",
    "depends": ["account"],
    "data": [
        "security/ir.model.access.csv",
        "views/res_company_views.xml",
        "views/account_account_views.xml",
        "wizard/bmd_account_check_views.xml",
        "wizard/bmd_account_migrate_views.xml",
        "views/bmd_mapping_views.xml",
        "views/bmd_partner_export_views.xml",
        "views/bmd_export_views.xml",
    ],
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
}
