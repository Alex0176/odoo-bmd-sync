from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

QUIET = {"bmd_no_personal_accounts": True, "tracking_disable": True}


class PersonalAccountsCase(TransactionCase):
    """Number ranges and collective accounts of their own, so real data cannot get in the way."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        Account = cls.env["account.account"]
        cls.revenue = Account.create({"code": "99984000", "name": "ZZ revenue", "account_type": "income"})
        cls.expense = Account.create({"code": "99985000", "name": "ZZ expense", "account_type": "expense"})
        cls.company.write({
            "bmd_auto_accounts": True,
            "bmd_debitor_from": 950001, "bmd_debitor_to": 950999,
            "bmd_kreditor_from": 960001, "bmd_kreditor_to": 960999,
        })
        cls.collective_rec = Account.create({
            "name": "Collective receivable", "code": "949000", "account_type": "asset_receivable",
            "bmd_collective": True})
        cls.collective_pay = Account.create({
            "name": "Collective payable", "code": "959000", "account_type": "liability_payable",
            "bmd_collective": True})
        cls.Partner = cls.env["res.partner"]

    def setUp(self):
        super().setUp()
        self.mig_partners = self.Partner

    def _partner(self, name, customer=False, supplier=False, **extra):
        """A partner as it existed before the module: on the collective accounts, no own account."""
        vals = {
            "name": name,
            "customer_rank": 1 if customer else 0,
            "supplier_rank": 1 if supplier else 0,
            "property_account_receivable_id": self.collective_rec.id,
            "property_account_payable_id": self.collective_pay.id,
        }
        vals.update(extra)
        partner = self.Partner.with_context(**QUIET).create(vals)
        self.mig_partners |= partner
        return partner

    def _invoice(self, partner, move_type="out_invoice", amount=100.0, date=None):
        move = self.env["account.move"].create({
            "move_type": move_type,
            "partner_id": partner.id,
            "invoice_date": date or fields.Date.today(),
            "invoice_line_ids": [Command.create({
                "name": "x", "quantity": 1, "price_unit": amount, "tax_ids": [],
                "account_id": (self.revenue if move_type.startswith("out") else self.expense).id,
            })],
        })
        move.action_post()
        return move

    def _old_invoice(self, partner, move_type="out_invoice", amount=100.0, date=None):
        """Posted before the module existed: lands on the collective account."""
        self.company.bmd_auto_accounts = False
        try:
            return self._invoice(partner, move_type, amount, date)
        finally:
            self.company.bmd_auto_accounts = True

    def _term_lines(self, move):
        return move.line_ids.filtered(lambda l: l.account_id.account_type in ("asset_receivable", "liability_payable"))

    def _mail_counts(self):
        self.env.flush_all()
        self.env.cr.execute("SELECT (SELECT count(*) FROM mail_mail), (SELECT count(*) FROM mail_notification)")
        return self.env.cr.fetchone()

    def _own_accounts(self, partner):
        return partner.property_account_receivable_id | partner.property_account_payable_id

    def _wizard(self, stage="b", confirm=True, batch=100):
        wizard = self.env["bmd.account.migrate"].create({
            "company_id": self.company.id, "stage": stage, "confirm_stage_b": confirm, "batch_size": batch,
            "partner_ids": [Command.set(self.mig_partners.ids)]})
        wizard.action_analyse()
        return wizard

    def _line(self, wizard, partner, account_type="asset_receivable"):
        return wizard.line_ids.filtered(lambda l: l.partner_id == partner and l.account_type == account_type)

    def _totals(self):
        self.env.flush_all()
        self.env.cr.execute("""
            SELECT a.account_type, COUNT(*), COALESCE(SUM(l.balance), 0), COALESCE(SUM(l.amount_residual), 0)
              FROM account_move_line l JOIN account_account a ON a.id = l.account_id
             WHERE l.parent_state = 'posted' AND a.account_type IN ('asset_receivable', 'liability_payable')
          GROUP BY 1 ORDER BY 1""")
        return self.env.cr.fetchall()


@tagged("post_install", "-at_install")
class TestOwnAccountsOnCreate(PersonalAccountsCase):
    def test_new_customer_gets_account_on_create(self):
        partner = self.Partner.create({"name": "New customer", "customer_rank": 1})
        account = partner.property_account_receivable_id
        self.assertEqual(account.code, "950001")
        self.assertEqual(account.name, "New customer")
        self.assertNotEqual(partner.property_account_payable_id.code, "960001")

    def test_new_supplier_gets_payable_only(self):
        partner = self.Partner.create({"name": "New supplier", "supplier_rank": 1})
        self.assertEqual(partner.property_account_payable_id.code, "960001")
        self.assertNotIn(partner.property_account_receivable_id.code, ("950001",))

    def test_partner_without_role_gets_nothing(self):
        before = self.env["account.account"].search_count([])
        self.Partner.create({"name": "Just an address"})
        self.assertEqual(self.env["account.account"].search_count([]), before)

    def test_multi_create_numbers_are_consecutive(self):
        partners = self.Partner.create([
            {"name": "Multi %s" % n, "customer_rank": 1} for n in range(3)])
        self.assertEqual(
            sorted(partners.mapped("property_account_receivable_id.code")), ["950001", "950002", "950003"])

    def test_contact_below_a_company_gets_none(self):
        parent = self.Partner.create({"name": "Parent firm", "is_company": True, "customer_rank": 1})
        before = self.env["account.account"].search_count([])
        contact = self.Partner.create({"name": "Contact", "parent_id": parent.id, "customer_rank": 1})
        self.assertEqual(self.env["account.account"].search_count([]), before)
        self.assertEqual(contact.commercial_partner_id, parent)
        self.assertEqual(contact.property_account_receivable_id, parent.property_account_receivable_id)

    def test_contact_becomes_commercial_when_parent_is_removed(self):
        parent = self.Partner.create({"name": "Parent firm", "is_company": True})
        contact = self.Partner.create({"name": "Former contact", "parent_id": parent.id, "customer_rank": 1})
        self.assertNotEqual(contact.property_account_receivable_id.name, "Former contact")
        contact.parent_id = False
        self.assertEqual(contact.property_account_receivable_id.name, "Former contact")

    def test_rank_raised_later_creates_the_account(self):
        partner = self.Partner.create({"name": "Later customer"})
        self.assertNotEqual(partner.property_account_receivable_id.name, "Later customer")
        partner._increase_rank("customer_rank")
        self.assertEqual(partner.property_account_receivable_id.name, "Later customer")

    def test_creation_is_idempotent(self):
        partner = self.Partner.create({"name": "Once", "customer_rank": 1, "supplier_rank": 1})
        accounts = self._own_accounts(partner)
        count = self.env["account.account"].search_count([])
        partner._bmd_provision_new()
        partner.write({"is_company": True})
        partner.write({"is_company": False})
        self.assertEqual(self._own_accounts(partner), accounts)
        self.assertEqual(self.env["account.account"].search_count([]), count)

    def test_switched_off_company_gets_none(self):
        self.company.bmd_auto_accounts = False
        partner = self.Partner.create({"name": "No auto", "customer_rank": 1})
        self.assertNotEqual(partner.property_account_receivable_id.name, "No auto")

    def test_import_context_can_suppress(self):
        partner = self.Partner.with_context(bmd_no_personal_accounts=True).create(
            {"name": "Import", "customer_rank": 1})
        self.assertNotEqual(partner.property_account_receivable_id.name, "Import")

    def test_archived_partner_gets_none(self):
        before = self.env["account.account"].search_count([])
        self.Partner.create({"name": "Archived", "customer_rank": 1, "active": False})
        self.assertEqual(self.env["account.account"].search_count([]), before)

    def test_creation_sends_no_mail(self):
        before = self._mail_counts()
        self.Partner.create([{"name": "Quiet %s" % n, "customer_rank": 1, "supplier_rank": 1} for n in range(3)])
        self.assertEqual(self._mail_counts(), before)


@tagged("post_install", "-at_install")
class TestProvisioning(PersonalAccountsCase):
    def test_provisioning_gives_existing_partners_accounts_once(self):
        customer = self._partner("Existing customer", customer=True)
        both = self._partner("Existing both", customer=True, supplier=True)
        mails = self._mail_counts()
        stats = self.company._bmd_provision_personal_accounts(batch_size=1)[self.company.id]
        self.assertGreaterEqual(stats["created"], 3)
        for partner, accounts in ((customer, 1), (both, 2)):
            own = self._own_accounts(partner) - self.collective_rec - self.collective_pay
            self.assertEqual(len(own), accounts)
        accounts = self.env["account.account"].search_count([])
        again = self.company._bmd_provision_personal_accounts()[self.company.id]
        self.assertEqual(again["created"], 0)
        self.assertEqual(self.env["account.account"].search_count([]), accounts)
        self.assertEqual(self._mail_counts(), mails)

    def test_provisioning_leaves_partners_with_old_postings(self):
        old = self._partner("Old postings", customer=True)
        self._old_invoice(old)
        stats = self.company._bmd_provision_personal_accounts()[self.company.id]
        self.assertGreaterEqual(stats["collective_postings"], 1)
        self.assertEqual(old.property_account_receivable_id, self.collective_rec)

    def test_provisioning_also_covers_partners_known_only_by_postings(self):
        partner = self._partner("Only postings")
        self._old_invoice(partner)
        partner.with_context(**QUIET).customer_rank = 0
        self.assertIn(partner.id, self.company._bmd_partner_roles())

    def test_provisioning_respects_switch_and_company(self):
        self.company.bmd_auto_accounts = False
        partner = self._partner("Switch off", customer=True)
        self.assertEqual(self.company._bmd_provision_personal_accounts(), {})
        self.assertEqual(partner.property_account_receivable_id, self.collective_rec)
        with self.assertRaises(UserError):
            self.company.action_bmd_provision_accounts()

    def test_company_button_reports_counts(self):
        self._partner("Button customer", customer=True)
        action = self.company.action_bmd_provision_accounts()
        self.assertEqual(action["tag"], "display_notification")
        self.assertIn("accounts created", action["params"]["message"])
        self.assertEqual(self.company.action_bmd_open_migration()["res_model"], "bmd.account.migrate")

    def test_install_hook_switches_on_and_provisions_quietly(self):
        from unittest.mock import patch

        from odoo.addons.bmd_sync import hooks
        calls = []

        def fake(companies, batch_size=200):
            calls.append((companies, companies.env.context.get("bmd_install_hook")))
            return {}

        self.company.bmd_auto_accounts = False
        with patch.object(type(self.env["res.company"]), "_bmd_provision_personal_accounts", fake):
            hooks.post_init_hook(self.env)
        self.assertTrue(self.company.bmd_auto_accounts)
        self.assertEqual(len(calls), 1)
        self.assertIn(self.company, calls[0][0])
        self.assertTrue(calls[0][1])

    def test_pilot_run_is_limited_to_the_chosen_partners(self):
        chosen = self._partner("Chosen", customer=True)
        other = self.Partner.with_context(**QUIET).create({
            "name": "Not chosen", "customer_rank": 1, "property_account_receivable_id": self.collective_rec.id})
        wizard = self._wizard()
        self.assertTrue(self._line(wizard, chosen))
        self.assertFalse(self._line(wizard, other))
        wizard.action_run()
        self.assertNotEqual(chosen.property_account_receivable_id, self.collective_rec)
        self.assertEqual(other.property_account_receivable_id, self.collective_rec)


@tagged("post_install", "-at_install")
class TestMigration(PersonalAccountsCase):
    def test_dry_run_changes_nothing_and_reports(self):
        a = self._partner("A customer", customer=True)
        move = self._old_invoice(a, amount=120.0)
        fresh = self._partner("Fresh customer", customer=True)
        accounts = self.env["account.account"].search_count([])
        totals, mails = self._totals(), self._mail_counts()
        wizard = self._wizard()
        self.assertEqual(self.env["account.account"].search_count([]), accounts)
        self.assertEqual(self._totals(), totals)
        self.assertEqual(self._mail_counts(), mails)
        self.assertEqual(self._term_lines(move).account_id, self.collective_rec)
        line = self._line(wizard, a)
        self.assertEqual(line.state, "ready_b")
        self.assertEqual(line.collective_account_ids, self.collective_rec)
        self.assertEqual(line.move_line_count, 1)
        self.assertEqual(line.move_count, 1)
        self.assertEqual(line.balance, 120.0)
        self.assertEqual(line.residual, 120.0)
        self.assertEqual(line.reconciled_count, 0)
        self.assertEqual(self._line(wizard, fresh).state, "ready_a")
        self.assertIn("nothing was changed", wizard.result_note)

    def test_stage_a_only_touches_partners_without_postings(self):
        a = self._partner("A customer", customer=True)
        move = self._old_invoice(a)
        fresh = self._partner("Fresh customer", customer=True)
        wizard = self._wizard(stage="a", confirm=False)
        wizard.action_run()
        self.assertEqual(self._line(wizard, fresh).state, "done")
        self.assertNotEqual(fresh.property_account_receivable_id, self.collective_rec)
        self.assertEqual(self._line(wizard, a).state, "ready_b")
        self.assertEqual(a.property_account_receivable_id, self.collective_rec)
        self.assertEqual(self._term_lines(move).account_id, self.collective_rec)

    def test_stage_b_needs_confirmation_and_the_dry_run(self):
        a = self._partner("A customer", customer=True)
        self._old_invoice(a)
        fresh = self.env["bmd.account.migrate"].create({
            "company_id": self.company.id, "stage": "b", "partner_ids": [Command.set(self.mig_partners.ids)]})
        with self.assertRaises(UserError):
            fresh.action_run()
        fresh.action_analyse()
        with self.assertRaises(UserError):
            fresh.action_run()
        fresh.confirm_stage_b = True
        fresh.action_run()
        self.assertEqual(self._line(fresh, a).state, "done")

    def test_stage_b_moves_all_postings_and_keeps_everything_else(self):
        a = self._partner("A customer", customer=True, supplier=True)
        invoice = self._old_invoice(a, amount=200.0)
        refund = self._old_invoice(a, "out_refund", amount=50.0)
        bill = self._old_invoice(a, "in_invoice", amount=70.0)
        (self._term_lines(invoice) | self._term_lines(refund)).reconcile()
        totals, mails = self._totals(), self._mail_counts()
        residuals = {m.id: m.amount_residual for m in invoice | refund | bill}
        matching = self._term_lines(invoice).matching_number
        self.assertTrue(matching)
        wizard = self._wizard()
        self.assertEqual(self._line(wizard, a).reconciled_count, 2)
        wizard.action_run()
        own_rec = a.property_account_receivable_id
        own_pay = a.property_account_payable_id
        self.assertNotEqual(own_rec, self.collective_rec)
        self.assertNotEqual(own_pay, self.collective_pay)
        self.assertEqual(self._term_lines(invoice).account_id, own_rec)
        self.assertEqual(self._term_lines(refund).account_id, own_rec)
        self.assertEqual(self._term_lines(bill).account_id, own_pay)
        self.assertEqual(self._line(wizard, a).state, "done")
        self.assertEqual(self._totals(), totals)
        self.assertEqual({m.id: m.amount_residual for m in invoice | refund | bill}, residuals)
        self.assertEqual(self._term_lines(invoice).matching_number, matching)
        self.assertEqual(self._term_lines(refund).matching_number, matching)
        self.assertEqual(self._mail_counts(), mails)
        body = " ".join(invoice.message_ids.mapped("body"))
        self.assertIn(self.collective_rec.display_name, body)
        self.assertIn(own_rec.display_name, body)
        self.assertIn("migration", " ".join(a.message_ids.mapped("body")))

    def test_new_postings_follow_after_the_migration(self):
        a = self._partner("A customer", customer=True)
        self._old_invoice(a)
        self._wizard().action_run()
        own = a.property_account_receivable_id
        self.assertEqual(self._term_lines(self._invoice(a)).account_id, own)

    def test_open_items_per_partner_are_unchanged(self):
        partners = [self._partner("Open %s" % n, customer=True) for n in range(3)]
        for n, partner in enumerate(partners):
            self._old_invoice(partner, amount=10.0 * (n + 1))
        before = {p.id: p.credit for p in partners}
        self._wizard().action_run()
        self.assertEqual({p.id: p.credit for p in partners}, before)
        self.assertEqual(len(set(p.property_account_receivable_id.id for p in partners)), 3)

    def test_blocked_by_hash(self):
        a = self._partner("Hashed", customer=True)
        move = self._old_invoice(a)
        self.env.cr.execute("UPDATE account_move SET inalterable_hash = 'x' WHERE id = %s", (move.id,))
        move.invalidate_recordset()
        wizard = self._wizard()
        line = self._line(wizard, a)
        self.assertEqual(line.state, "blocked")
        self.assertIn("hashed", line.reason)
        wizard.action_run()
        self.assertEqual(self._term_lines(move).account_id, self.collective_rec)
        self.assertEqual(a.property_account_receivable_id, self.collective_rec)

    def test_blocked_by_lock_date(self):
        a = self._partner("Locked", customer=True)
        move = self._old_invoice(a, date="2031-05-05")
        # the ORM refuses to lock a period with unreconciled bank lines of the real data, so set it directly
        self.env.cr.execute("UPDATE res_company SET fiscalyear_lock_date = '2031-12-31' WHERE id = %s", (self.company.id,))
        self.company.invalidate_recordset()
        wizard = self._wizard()
        line = self._line(wizard, a)
        self.assertEqual(line.state, "blocked")
        self.assertIn("locked period", line.reason)
        wizard.action_run()
        self.assertEqual(self._term_lines(move).account_id, self.collective_rec)

    def test_blocked_by_reconciliation_with_another_partner(self):
        a = self._partner("Partner one", customer=True)
        b = self._partner("Partner two", customer=True)
        inv = self._old_invoice(a, amount=100.0)
        refund = self._old_invoice(b, "out_refund", amount=100.0)
        (self._term_lines(inv) | self._term_lines(refund)).reconcile()
        wizard = self._wizard()
        for partner in (a, b):
            line = self._line(wizard, partner)
            self.assertEqual(line.state, "blocked")
            self.assertIn("other partners", line.reason)
        wizard.action_run()
        self.assertEqual(self._term_lines(inv).account_id, self.collective_rec)
        self.assertEqual(self._term_lines(refund).account_id, self.collective_rec)

    def test_blocked_by_entry_that_already_breaks_the_odoo_rule(self):
        a = self._partner("Broken", customer=True)
        move = self._old_invoice(a)
        self.env.cr.execute(
            "UPDATE account_move_line SET display_type = 'product' WHERE move_id = %s AND account_id = %s",
            (move.id, self.collective_rec.id))
        self.env["account.move.line"].invalidate_model()
        wizard = self._wizard()
        line = self._line(wizard, a)
        self.assertEqual(line.state, "blocked")
        self.assertIn("violate", line.reason)

    def test_one_blocked_partner_does_not_stop_the_others(self):
        bad = self._partner("Bad", customer=True)
        good = self._partner("Good", customer=True)
        bad_move = self._old_invoice(bad)
        good_move = self._old_invoice(good)
        self.env.cr.execute("UPDATE account_move SET inalterable_hash = 'x' WHERE id = %s", (bad_move.id,))
        bad_move.invalidate_recordset()
        wizard = self._wizard()
        wizard.action_run()
        self.assertEqual(self._line(wizard, bad).state, "blocked")
        self.assertEqual(self._line(wizard, good).state, "done")
        self.assertNotEqual(self._term_lines(good_move).account_id, self.collective_rec)

    def test_batches_are_resumable_and_idempotent(self):
        partners = [self._partner("Batch %s" % n, customer=True) for n in range(3)]
        for partner in partners:
            self._old_invoice(partner)
        wizard = self._wizard(batch=2)
        wizard.action_run()
        self.assertEqual(wizard.count_done, 2)
        self.assertEqual(wizard.count_ready_b, 1)
        totals = self._totals()
        # a second wizard sees the finished partners as done and only the rest as work
        again = self._wizard(batch=2)
        self.assertEqual(again.count_ready_b, 1)
        again.action_run()
        self.assertEqual(again.count_ready_b, 0)
        accounts = self.env["account.account"].search_count([])
        # running the first wizard again must not create anything new
        wizard.action_run()
        self.assertEqual(wizard.count_done, 3)
        self.assertEqual(self.env["account.account"].search_count([]), accounts)
        self.assertEqual(self._totals(), totals)
        third = self._wizard()
        self.assertEqual((third.count_ready_a, third.count_ready_b), (0, 0))

    def test_account_numbers_stay_gap_free_and_unique(self):
        partners = [self._partner("Number %s" % n, customer=True, supplier=True) for n in range(4)]
        for partner in partners:
            self._old_invoice(partner)
            self._old_invoice(partner, "in_invoice")
        self._wizard().action_run()
        rec = sorted(int(p.property_account_receivable_id.code) for p in partners)
        pay = sorted(int(p.property_account_payable_id.code) for p in partners)
        self.assertEqual(rec, list(range(rec[0], rec[0] + 4)))
        self.assertEqual(pay, list(range(pay[0], pay[0] + 4)))
        self.assertEqual(rec[0], 950001)
        self.assertEqual(pay[0], 960001)
        self.assertEqual(len(set(rec)), 4)

    def test_draft_entries_move_with_the_partner(self):
        a = self._partner("Draft customer", customer=True)
        self._old_invoice(a)
        self.company.bmd_auto_accounts = False
        draft = self.env["account.move"].create({
            "move_type": "out_invoice", "partner_id": a.id, "invoice_date": fields.Date.today(),
            "invoice_line_ids": [Command.create({
                "name": "x", "quantity": 1, "price_unit": 10.0, "tax_ids": [], "account_id": self.revenue.id})]})
        self.company.bmd_auto_accounts = True
        self.assertEqual(self._term_lines(draft).account_id, self.collective_rec)
        self._wizard().action_run()
        self.assertEqual(self._term_lines(draft).account_id, a.property_account_receivable_id)

    def test_contact_postings_move_with_the_company(self):
        parent = self._partner("Parent customer", customer=True, is_company=True)
        contact = self.Partner.with_context(**QUIET).create({
            "name": "Contact", "parent_id": parent.id, "customer_rank": 1,
            "property_account_receivable_id": self.collective_rec.id})
        move = self._old_invoice(contact)
        wizard = self._wizard()
        self.assertEqual(self._line(wizard, parent).move_line_count, 1)
        wizard.action_run()
        self.assertEqual(self._term_lines(move).account_id, parent.property_account_receivable_id)

    def test_wizard_refuses_a_company_the_user_cannot_use(self):
        other = self.env["res.company"].create({"name": "ZZ Other company"})
        wizard = self.env["bmd.account.migrate"].create({"company_id": other.id})
        user = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "zz_mig", "login": "zz_mig", "company_id": self.company.id,
            "company_ids": [Command.set(self.company.ids)],
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id, self.env.ref("account.group_account_manager").id])]})
        with self.assertRaises(UserError):
            wizard.with_user(user).action_analyse()
