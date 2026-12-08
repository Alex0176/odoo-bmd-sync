def post_init_hook(env):
    """Give every existing customer and supplier its own account (stage A). Old postings stay where they are."""
    companies = env["res.company"].sudo().search([])
    # Companies exist before the field does, so make the default explicit for them.
    companies.write({"bmd_auto_accounts": True})
    companies.with_context(bmd_install_hook=True)._bmd_provision_personal_accounts()
