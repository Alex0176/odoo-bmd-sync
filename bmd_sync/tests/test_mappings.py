from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

PERIOD = ("2031-01-01", "2031-12-31")
OTHER_PERIOD = ("2032-01-01", "2032-12-31")


@tagged("post_install", "-at_install")
class TestBmdMappings(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.country = cls.company.account_fiscal_country_id or cls.env.ref("base.at")
        Account = cls.env["account.account"]
        cls.revenue = Account.create({"code": "99984000", "name": "ZZ revenue", "account_type": "income"})
        cls.expense = Account.create({"code": "99985000", "name": "ZZ expense", "account_type": "expense"})
        cls.sale_tax = cls._tax(cls, "ZZ sale 20", 20.0, "sale")
        cls.sale_tax_10 = cls._tax(cls, "ZZ sale 10", 10.0, "sale")
        cls.purchase_tax = cls._tax(cls, "ZZ purchase 20", 20.0, "purchase")
        cls.unused_tax = cls._tax(cls, "ZZ unused", 5.0, "sale")
        Journal = cls.env["account.journal"]
        cls.sale_journal = Journal.create({
            "name": "ZZ sales", "code": "ZZS", "type": "sale", "default_account_id": cls.revenue.id,
            "company_id": cls.company.id})
        cls.purchase_journal = Journal.create({
            "name": "ZZ purchases", "code": "ZZP", "type": "purchase", "default_account_id": cls.expense.id,
            "company_id": cls.company.id})
        cls.unused_journal = cls.env["account.journal"].create({
            "name": "ZZ unused", "code": "ZZU", "type": "general", "company_id": cls.company.id})
        cls.partner = cls.env["res.partner"].create({"name": "ZZ Partner"})

    def _tax(self, name, amount, use, company=None, **vals):
        company = company or self.company
        return self.env["account.tax"].create({
            "name": name, "amount": amount, "type_tax_use": use, "company_id": company.id,
            "country_id": self.country.id, **vals})

    def _invoice(self, move_type, taxes, date="2031-03-15", journal=None, account=None):
        if move_type.startswith("out"):
            account = account or self.revenue
            journal = journal or self.sale_journal
        else:
            account = account or self.expense
            journal = journal or self.purchase_journal
        move = self.env["account.move"].create({
            "move_type": move_type,
            "partner_id": self.partner.id,
            "journal_id": journal.id,
            "invoice_date": date,
            "date": date,
            "invoice_line_ids": [Command.create({
                "name": "x", "quantity": 1, "price_unit": 100.0,
                "tax_ids": [Command.set(taxes.ids)], "account_id": account.id})],
        })
        move.action_post()
        return move

    def _check(self, period=PERIOD, company=None):
        return self.env["bmd.mapping.check"].create({
            "company_id": (company or self.company).id, "date_from": period[0], "date_to": period[1]})

    def test_unmapped_finds_used_taxes_only(self):
        self._invoice("out_invoice", self.sale_tax)
        self._invoice("in_invoice", self.purchase_tax)
        unmapped = self.env["account.tax"]._bmd_unmapped(self.company, *PERIOD)
        self.assertIn(self.sale_tax, unmapped)
        self.assertIn(self.purchase_tax, unmapped)
        self.assertNotIn(self.unused_tax, unmapped)
        self.assertNotIn(self.sale_tax_10, unmapped)

    def test_mapped_tax_is_not_reported(self):
        self.sale_tax.bmd_steuercode = " ZZ1 "
        self._invoice("out_invoice", self.sale_tax)
        self.assertEqual(self.sale_tax._bmd_code(), "ZZ1")
        self.assertNotIn(self.sale_tax, self.env["account.tax"]._bmd_unmapped(self.company, *PERIOD))
        self.sale_tax.bmd_steuercode = "   "
        self.assertIn(self.sale_tax, self.env["account.tax"]._bmd_unmapped(self.company, *PERIOD))

    def test_period_and_posting_state(self):
        self._invoice("out_invoice", self.sale_tax)
        draft = self.env["account.move"].create({
            "move_type": "out_invoice", "partner_id": self.partner.id, "invoice_date": "2031-04-01",
            "invoice_line_ids": [Command.create({
                "name": "x", "price_unit": 1.0, "tax_ids": [Command.set(self.sale_tax_10.ids)],
                "account_id": self.revenue.id})],
        })
        self.assertEqual(draft.state, "draft")
        Tax = self.env["account.tax"]
        self.assertIn(self.sale_tax, Tax._bmd_unmapped(self.company, *PERIOD))
        self.assertNotIn(self.sale_tax_10, Tax._bmd_unmapped(self.company, *PERIOD))
        self.assertNotIn(self.sale_tax, Tax._bmd_unmapped(self.company, *OTHER_PERIOD))

    def test_tax_group_reports_children(self):
        child = self._tax("ZZ child", 7.0, "none")
        group = self._tax("ZZ group", 0.0, "sale", amount_type="group", children_tax_ids=[Command.set(child.ids)])
        self._invoice("out_invoice", group)
        unmapped = self.env["account.tax"]._bmd_unmapped(self.company, *PERIOD)
        self.assertIn(child, unmapped)
        self.assertNotIn(group, unmapped)

    def test_journals(self):
        move = self._invoice("out_invoice", self.sale_tax)
        usage = self.env["account.journal"]._bmd_usage(self.company, *PERIOD)
        self.assertIn(self.sale_journal, usage)
        self.assertNotIn(self.unused_journal, usage)
        self.assertEqual(usage[self.sale_journal]["moves"], 1)
        self.assertEqual(usage[self.sale_journal]["lines"], len(move.line_ids))
        Journal = self.env["account.journal"]
        self.assertIn(self.sale_journal, Journal._bmd_unmapped(self.company, *PERIOD))
        self.assertNotIn(self.unused_journal, Journal._bmd_unmapped(self.company, *PERIOD))
        self.assertNotIn(self.sale_journal, Journal._bmd_unmapped(self.company, *OTHER_PERIOD))
        self.sale_journal.bmd_symbol = "ZA"
        self.assertEqual(self.sale_journal._bmd_symbol(), "ZA")
        self.assertNotIn(self.sale_journal, Journal._bmd_unmapped(self.company, *PERIOD))

    def test_wizard_lists_and_marks_missing(self):
        self.sale_tax_10.bmd_steuercode = "ZZ2"
        self._invoice("out_invoice", self.sale_tax)
        self._invoice("out_invoice", self.sale_tax_10, date="2031-03-16")
        check = self._check()
        check.action_check()
        taxes = check.tax_line_ids.mapped("tax_id")
        self.assertIn(self.sale_tax, taxes)
        self.assertIn(self.sale_tax_10, taxes)
        self.assertNotIn(self.unused_tax, taxes)
        line = check.tax_line_ids.filtered(lambda l: l.tax_id == self.sale_tax)
        self.assertTrue(line.missing)
        self.assertEqual(line.move_count, 1)
        self.assertFalse(check.tax_line_ids.filtered(lambda l: l.tax_id == self.sale_tax_10).missing)
        self.assertEqual(check.journal_line_ids.mapped("journal_id"), self.sale_journal)
        self.assertGreaterEqual(check.unmapped_count, 2)

    def test_apply_writes_back(self):
        self._invoice("out_invoice", self.sale_tax)
        check = self._check()
        check.action_check()
        tax_line = check.tax_line_ids.filtered(lambda l: l.tax_id == self.sale_tax)
        tax_line.bmd_steuercode = " ZZ5 "
        journal_line = check.journal_line_ids.filtered(lambda l: l.journal_id == self.sale_journal)
        journal_line.write({"bmd_symbol": "ZA", "bmd_mappe": "ZZ-Folder"})
        check.action_apply()
        self.assertEqual(self.sale_tax.bmd_steuercode, "ZZ5")
        self.assertEqual(self.sale_journal.bmd_symbol, "ZA")
        self.assertEqual(self.sale_journal.bmd_mappe, "ZZ-Folder")
        self.assertFalse(check.tax_line_ids.filtered(lambda l: l.tax_id == self.sale_tax).missing)
        self.assertNotIn(self.sale_tax, self.env["account.tax"]._bmd_unmapped(self.company, *PERIOD))

    def test_apply_can_clear_a_code(self):
        self.sale_tax.bmd_steuercode = "ZZ5"
        self._invoice("out_invoice", self.sale_tax)
        check = self._check()
        check.action_check()
        check.tax_line_ids.filtered(lambda l: l.tax_id == self.sale_tax).bmd_steuercode = ""
        check.action_apply()
        self.assertFalse(self.sale_tax.bmd_steuercode)

    def test_conflict_different_rate(self):
        self.sale_tax.bmd_steuercode = "ZZ9"
        self.sale_tax_10.bmd_steuercode = "ZZ9"
        conflicts = self.env["account.tax"]._bmd_conflicts(self.company, *PERIOD)
        found = {code: taxes for code, taxes, _reason in conflicts}
        self.assertEqual(found["ZZ9"], self.sale_tax | self.sale_tax_10)
        self._invoice("out_invoice", self.sale_tax)
        check = self._check()
        check.action_check()
        self.assertIn("ZZ9", check.warnings)
        self.assertTrue(check.tax_line_ids.filtered(lambda l: l.tax_id == self.sale_tax).conflict)

    def test_conflict_sale_and_purchase(self):
        self.sale_tax.bmd_steuercode = "ZZ8"
        self.purchase_tax.bmd_steuercode = "ZZ8"
        conflicts = {c: (t, r) for c, t, r in self.env["account.tax"]._bmd_conflicts(self.company, *PERIOD)}
        self.assertEqual(conflicts["ZZ8"][0], self.sale_tax | self.purchase_tax)
        self.assertIn("purchase", conflicts["ZZ8"][1])

    def test_no_conflict_for_same_rate_and_use(self):
        twin = self._tax("ZZ sale 20 twin", 20.0, "sale")
        self.sale_tax.bmd_steuercode = "ZZ7"
        twin.bmd_steuercode = "ZZ7"
        codes = [c for c, _t, _r in self.env["account.tax"]._bmd_conflicts(self.company, *PERIOD)]
        self.assertNotIn("ZZ7", codes)

    def test_archived_unused_tax_does_not_conflict(self):
        self.sale_tax.bmd_steuercode = "ZZ6"
        self.sale_tax_10.write({"bmd_steuercode": "ZZ6", "active": False})
        codes = [c for c, _t, _r in self.env["account.tax"]._bmd_conflicts(self.company, *PERIOD)]
        self.assertNotIn("ZZ6", codes)

    def test_period_order_is_checked(self):
        check = self._check(period=("2031-12-31", "2031-01-01"))
        with self.assertRaises(UserError):
            check.action_check()

    def test_companies_are_separated(self):
        other = self.env["res.company"].create({"name": "ZZ Other company", "country_id": self.country.id})
        other_group = self.env["account.tax.group"].create({"name": "ZZ other group", "company_id": other.id})
        other_tax = self._tax("ZZ other sale 20", 20.0, "sale", company=other, tax_group_id=other_group.id)
        other_account = self.env["account.account"].create({
            "name": "ZZ other income", "code": "ZZ4000", "account_type": "income", "company_ids": [Command.link(other.id)]})
        other_receivable = self.env["account.account"].create({
            "name": "ZZ other receivable", "code": "ZZ1200", "account_type": "asset_receivable",
            "reconcile": True, "company_ids": [Command.link(other.id)]})
        other_journal = self.env["account.journal"].create({
            "name": "ZZ other sales", "code": "ZZS", "type": "sale", "company_id": other.id})
        self.partner.with_company(other).property_account_receivable_id = other_receivable
        self._invoice("out_invoice", self.sale_tax)
        self.env["account.move"].with_company(other).create({
            "move_type": "out_invoice", "partner_id": self.partner.id, "journal_id": other_journal.id,
            "invoice_date": "2031-03-15", "company_id": other.id,
            "invoice_line_ids": [Command.create({
                "name": "x", "price_unit": 100.0, "tax_ids": [Command.set(other_tax.ids)],
                "account_id": other_account.id})],
        }).action_post()
        Tax = self.env["account.tax"]
        Journal = self.env["account.journal"]
        self.assertIn(other_tax, Tax._bmd_unmapped(other, *PERIOD))
        self.assertNotIn(other_tax, Tax._bmd_unmapped(self.company, *PERIOD))
        self.assertNotIn(self.sale_tax, Tax._bmd_unmapped(other, *PERIOD))
        self.assertIn(other_journal, Journal._bmd_unmapped(other, *PERIOD))
        self.assertNotIn(other_journal, Journal._bmd_unmapped(self.company, *PERIOD))
        # the same code in two companies is no conflict
        self.sale_tax.bmd_steuercode = "ZZ3"
        other_tax.bmd_steuercode = "ZZ3"
        for company in (self.company, other):
            self.assertNotIn("ZZ3", [c for c, _t, _r in Tax._bmd_conflicts(company, *PERIOD)])
        # the wizard refuses a company outside the company switcher
        check = self._check(company=other).with_context(allowed_company_ids=[self.company.id])
        with self.assertRaises(UserError):
            check.action_check()
        check = check.with_context(allowed_company_ids=[self.company.id, other.id])
        check.action_check()
        self.assertEqual(check.tax_line_ids.tax_id, other_tax)
        self.assertEqual(check.journal_line_ids.journal_id, other_journal)
        # a line of another company is never written
        check.tax_line_ids.tax_id = self.sale_tax
        check.tax_line_ids.bmd_steuercode = "ZZ4"
        check.action_apply()
        self.assertEqual(self.sale_tax.bmd_steuercode, "ZZ3")
