from odoo import Command, fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install")
class TestPersonalAccounts(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        Account0 = cls.env["account.account"]
        cls.revenue = Account0.create({"code": "99984000", "name": "ZZ revenue", "account_type": "income"})
        cls.expense = Account0.create({"code": "99985000", "name": "ZZ expense", "account_type": "expense"})
        cls.company.write({
            "bmd_auto_accounts": True,
            "bmd_debitor_from": 950001, "bmd_debitor_to": 950999,
            "bmd_kreditor_from": 960001, "bmd_kreditor_to": 960999,
        })
        Account = cls.env["account.account"]
        cls.collective_rec = Account.create({
            "name": "Collective receivable", "code": "949000", "account_type": "asset_receivable",
            "bmd_collective": True})
        cls.collective_pay = Account.create({
            "name": "Collective payable", "code": "959000", "account_type": "liability_payable",
            "bmd_collective": True})
        cls.shared = Account.create({"name": "Shared receivable", "code": "949500", "account_type": "asset_receivable"})
        Partner = cls.env["res.partner"]
        cls.customer = Partner.create({"name": "BMD Customer"})
        cls.supplier = Partner.create({"name": "BMD Supplier"})
        for partner in (cls.customer, cls.supplier):
            partner.write({
                "property_account_receivable_id": cls.collective_rec.id,
                "property_account_payable_id": cls.collective_pay.id,
            })

    def _invoice(self, partner, move_type="out_invoice", post=True):
        move = self.env["account.move"].create({
            "move_type": move_type,
            "partner_id": partner.id,
            "invoice_date": fields.Date.today(),
            "invoice_line_ids": [Command.create({
                "name": "x", "quantity": 1, "price_unit": 100.0, "tax_ids": [],
                "account_id": (self.revenue if move_type.startswith("out") else self.expense).id,
            })],
        })
        if post:
            move.action_post()
        return move

    def _term_account(self, move):
        return move.line_ids.filtered(
            lambda l: l.account_id.account_type in ("asset_receivable", "liability_payable")).account_id

    def test_new_customer_gets_own_account(self):
        move = self._invoice(self.customer)
        account = self._term_account(move)
        self.assertNotEqual(account, self.collective_rec)
        self.assertEqual(account.code, "950001")
        self.assertEqual(account.name, "BMD Customer")
        self.assertEqual(self.customer.property_account_receivable_id, account)
        self.assertTrue(account.reconcile)

    def test_new_supplier_gets_own_account_and_numbers_continue(self):
        first = self._term_account(self._invoice(self.supplier, "in_invoice"))
        other = self.env["res.partner"].create({
            "name": "Second supplier", "property_account_payable_id": self.collective_pay.id})
        second = self._term_account(self._invoice(other, "in_invoice"))
        self.assertEqual((first.code, second.code), ("960001", "960002"))

    def test_second_invoice_reuses_account(self):
        first = self._term_account(self._invoice(self.customer))
        second = self._term_account(self._invoice(self.customer))
        self.assertEqual(first, second)

    def test_credit_note_uses_same_account(self):
        invoice = self._term_account(self._invoice(self.customer))
        refund = self._term_account(self._invoice(self.customer, "out_refund"))
        self.assertEqual(invoice, refund)

    def _old_invoice(self, partner, move_type="out_invoice"):
        """An entry as it was booked before the module: on the collective account."""
        self.company.bmd_auto_accounts = False
        try:
            return self._invoice(partner, move_type)
        finally:
            self.company.bmd_auto_accounts = True

    def test_default_is_on(self):
        self.assertTrue(self.env["res.company"].default_get(["bmd_auto_accounts"])["bmd_auto_accounts"])
        self.assertTrue(self.env["res.company"].create({"name": "ZZ new company"}).bmd_auto_accounts)

    def test_partner_with_old_postings_stays_on_collective_until_migrated(self):
        old = self.env["res.partner"].create({
            "name": "Old customer", "property_account_receivable_id": self.collective_rec.id})
        first = self._old_invoice(old)
        self.assertEqual(self._term_account(first), self.collective_rec)
        second = self._invoice(old)
        self.assertEqual(self._term_account(second), self.collective_rec)
        self.assertEqual(old.property_account_receivable_id, self.collective_rec)
        self.assertIn("migration assistant", " ".join(second.message_ids.mapped("body")))

    def test_switch_off_keeps_collective(self):
        self.company.bmd_auto_accounts = False
        move = self._invoice(self.customer)
        self.assertEqual(self._term_account(move), self.collective_rec)

    def test_vendor_bill_and_refunds_get_own_accounts(self):
        bill = self._term_account(self._invoice(self.supplier, "in_invoice"))
        credit = self._term_account(self._invoice(self.customer, "out_refund"))
        vendor_credit = self._term_account(self._invoice(self.supplier, "in_refund"))
        self.assertEqual(vendor_credit, bill)
        self.assertEqual((bill.code, credit.code), ("960001", "950001"))

    def test_miscellaneous_entry_gets_own_account(self):
        partner = self.env["res.partner"].create({"name": "Misc customer"})
        move = self.env["account.move"].create({
            "move_type": "entry", "date": fields.Date.today(), "line_ids": [
                Command.create({"name": "x", "account_id": self.collective_rec.id, "debit": 5.0, "partner_id": partner.id}),
                Command.create({"name": "x", "account_id": self.revenue.id, "credit": 5.0})]})
        move.action_post()
        account = move.line_ids.filtered(lambda l: l.partner_id).account_id
        self.assertNotEqual(account, self.collective_rec)
        self.assertEqual(account.code, "950001")

    def test_payment_gets_own_account(self):
        journal = self.env["account.journal"].search([("type", "=", "bank"), ("company_id", "=", self.company.id)], limit=1)
        if not journal:
            self.skipTest("no bank journal")
        payment = self.env["account.payment"].create({
            "payment_type": "inbound", "partner_type": "customer", "partner_id": self.customer.id,
            "amount": 50.0, "journal_id": journal.id})
        payment.action_post()
        account = payment.move_id.line_ids.filtered(lambda l: l.account_id.account_type == "asset_receivable").account_id
        self.assertNotEqual(account, self.collective_rec)
        self.assertEqual(self.customer.property_account_receivable_id, account)

    def test_lines_of_a_contact_use_the_account_of_the_company(self):
        company_partner = self.env["res.partner"].create({"name": "Parent customer"})
        contact = self.env["res.partner"].create({"name": "Contact person", "parent_id": company_partner.id})
        account = self._term_account(self._invoice(contact))
        self.assertEqual(company_partner.property_account_receivable_id, account)
        self.assertEqual(account.name, "Parent customer")

    def test_lowest_free_number_skips_chart_accounts_and_fills_gaps(self):
        self.env["account.account"].create({"name": "Chart", "code": "950001", "account_type": "asset_current"})
        first = self._term_account(self._invoice(self.customer))
        self.assertEqual(first.code, "950002")
        self.env["account.account"].create({"name": "Gap", "code": "950004", "account_type": "asset_current"})
        other = self.env["res.partner"].create({
            "name": "Gap partner", "property_account_receivable_id": self.collective_rec.id})
        self.assertEqual(self._term_account(self._invoice(other)).code, "950003")

    def test_default_account_counts_as_collective(self):
        default = self.env["account.account"].create({
            "name": "Default rec", "code": "949100", "account_type": "asset_receivable"})
        self.env["ir.default"].set("res.partner", "property_account_receivable_id", default.id, company_id=self.company.id)
        partner = self.env["res.partner"].create({"name": "Default partner"})
        self.assertEqual(partner.property_account_receivable_id, default)
        account = self._term_account(self._invoice(partner))
        self.assertNotEqual(account, default)

    def test_range_exhausted(self):
        self.company.bmd_debitor_to = 950001
        self._invoice(self.customer)
        other = self.env["res.partner"].create({
            "name": "No number left", "property_account_receivable_id": self.collective_rec.id})
        with self.assertRaises(UserError):
            self._invoice(other)

    def test_check_lists_collective_postings(self):
        self.company.bmd_auto_accounts = False
        self._invoice(self.customer)
        wizard = self.env["bmd.account.check"].create({"company_id": self.company.id})
        wizard.action_check()
        findings = wizard.line_ids.filtered(lambda l: l.partner_id == self.customer)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings.account_id, self.collective_rec)
        self.assertFalse(findings.personal_account_id)

    def test_ranges_must_not_overlap(self):
        with self.assertRaises(ValidationError):
            self.company.bmd_kreditor_from = 950500

    def test_detect_collective_reports_the_result(self):
        self.company.bmd_auto_accounts = False
        wizard = self.env["bmd.account.check"].create({"company_id": self.company.id, "threshold": 1000000})
        wizard.action_detect_collective()
        self.assertIn("No account", wizard.result_note)
        for name in ("A", "B"):
            partner = self.env["res.partner"].create({"name": "ZZ " + name})
            self.env["account.move"].create({
                "move_type": "entry", "date": "2033-03-15", "line_ids": [
                    Command.create({"name": "x", "account_id": self.shared.id, "debit": 1.0, "partner_id": partner.id}),
                    Command.create({"name": "x", "account_id": self.revenue.id, "credit": 1.0})]}).action_post()
        wizard.threshold = 2
        wizard.action_detect_collective()
        self.assertTrue(self.shared.bmd_collective)
        self.assertIn(self.shared.display_name, wizard.result_note)
        self.assertIn(self.company.name, wizard.display_name)

    def test_wizard_refuses_a_company_the_user_cannot_use(self):
        other = self.env["res.company"].create({"name": "ZZ Other company"})
        wizard = self.env["bmd.account.check"].create({"company_id": other.id})
        user = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "zz_acc", "login": "zz_acc", "company_id": self.company.id, "company_ids": [Command.set(self.company.ids)],
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id, self.env.ref("account.group_account_manager").id])]})
        with self.assertRaises(UserError):
            wizard.with_user(user).action_detect_collective()
        with self.assertRaises(UserError):
            wizard.with_user(user).action_check()
