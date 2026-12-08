import csv
import io
from datetime import date, timedelta
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

PERIOD = ("2033-01-01", "2033-12-31")
DAY = "2033-03-15"


def parse(data, delimiter=";", encoding="utf-8-sig"):
    return list(csv.DictReader(io.StringIO(data.decode(encoding)), delimiter=delimiter))


def number(text):
    return float(text.replace(",", "."))


@tagged("post_install", "-at_install")
class TestBookingExport(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.write({
            "bmd_auto_accounts": False, "bmd_tax_mode": "gross", "bmd_amount_mode": "bc",
            "bmd_belegnr_mode": "name",
            "bmd_booking_columns": (
                "satzart,konto,gkonto:gKonto,belegnr,belegdatum,steuercode,buchcode,betrag,prozent,steuer,"
                "fwbetrag,fwsteuer,waehrung,text,buchsymbol"),
            "bmd_booking_delimiter": ";", "bmd_booking_encoding": "utf-8-sig",
            "bmd_booking_date_format": "%d.%m.%Y", "bmd_booking_decimal_sep": ","})
        country = cls.company.account_fiscal_country_id or cls.env.ref("base.at")
        Account = cls.env["account.account"]

        def account(code, name, account_type, **vals):
            return Account.create({"code": code, "name": name, "account_type": account_type, **vals})

        cls.rec_customer = account("99981100", "ZZ customer", "asset_receivable")
        cls.rec_foreign = account("99981110", "ZZ customer foreign", "asset_receivable")
        cls.rec_collective = account("99981150", "ZZ collective receivable", "asset_receivable", bmd_collective=True)
        cls.pay_supplier = account("99982100", "ZZ supplier", "liability_payable")
        cls.revenue = account("99984000", "ZZ revenue", "income")
        cls.revenue_10 = account("99984010", "ZZ revenue reduced", "income")
        cls.expense = account("99985000", "ZZ expense", "expense")
        cls.vat_out = account("99983500", "ZZ output tax", "liability_current")
        cls.vat_in = account("99983600", "ZZ input tax", "asset_current")
        cls.bank = account("99981800", "ZZ bank", "asset_cash")

        Partner = cls.env["res.partner"]
        cls.customer = Partner.create({
            "name": "ZZ Customer", "property_account_receivable_id": cls.rec_customer.id})
        cls.customer_foreign = Partner.create({
            "name": "ZZ Foreign customer", "property_account_receivable_id": cls.rec_foreign.id})
        cls.customer_collective = Partner.create({
            "name": "ZZ Collective customer", "property_account_receivable_id": cls.rec_collective.id})
        cls.supplier = Partner.create({
            "name": "ZZ Supplier", "property_account_payable_id": cls.pay_supplier.id})

        def tax(name, amount, use, code, tax_account):
            def repartition():
                return [
                    Command.create({"repartition_type": "base"}),
                    Command.create({"repartition_type": "tax", "account_id": tax_account.id}),
                ]
            return cls.env["account.tax"].create({
                "name": name, "amount": amount, "type_tax_use": use, "company_id": cls.company.id,
                "country_id": country.id, "bmd_steuercode": code,
                "invoice_repartition_line_ids": repartition(),
                "refund_repartition_line_ids": repartition(),
            })

        cls.tax_sale = tax("ZZ sale 20", 20.0, "sale", "1", cls.vat_out)
        cls.tax_sale_10 = tax("ZZ sale 10", 10.0, "sale", "3", cls.vat_out)
        cls.tax_purchase = tax("ZZ purchase 20", 20.0, "purchase", "2", cls.vat_in)
        cls.tax_nocode = tax("ZZ sale no code", 13.0, "sale", False, cls.vat_out)

        Journal = cls.env["account.journal"]
        cls.j_sale = Journal.create({
            "name": "ZZ sales", "code": "ZZS", "type": "sale", "default_account_id": cls.revenue.id,
            "bmd_symbol": "AR", "company_id": cls.company.id})
        cls.j_purchase = Journal.create({
            "name": "ZZ purchases", "code": "ZZP", "type": "purchase", "default_account_id": cls.expense.id,
            "bmd_symbol": "ER", "company_id": cls.company.id})
        cls.j_bank = Journal.create({
            "name": "ZZ bank", "code": "ZZB", "type": "bank", "default_account_id": cls.bank.id,
            "bmd_symbol": "BK", "company_id": cls.company.id})
        cls.j_misc = Journal.create({
            "name": "ZZ misc", "code": "ZZM", "type": "general", "bmd_symbol": "SB", "company_id": cls.company.id})
        cls.journals = cls.j_sale + cls.j_purchase + cls.j_bank + cls.j_misc

        cls.usd = cls.env.ref("base.USD")
        cls.usd.active = True
        cls.env["res.currency.rate"].create({
            "currency_id": cls.usd.id, "name": "2033-01-01", "rate": 2.0, "company_id": cls.company.id})

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _invoice(self, move_type, partner, lines, currency=None, date=DAY, post=True):
        """lines: [(account, price, taxes)]"""
        journal = self.j_sale if move_type.startswith("out") else self.j_purchase
        move = self.env["account.move"].create({
            "move_type": move_type, "partner_id": partner.id, "journal_id": journal.id,
            "invoice_date": date, "date": date, "ref": "ZZ-REF",
            "currency_id": (currency or self.company.currency_id).id,
            "invoice_line_ids": [Command.create({
                "name": "ZZ item", "quantity": 1, "price_unit": price, "account_id": acc.id,
                "tax_ids": [Command.set(taxes.ids)]}) for acc, price, taxes in lines],
        })
        if post:
            move.action_post()
        return move

    def _entry(self, journal, lines, date=DAY):
        """lines: [(account, debit, credit, partner)]"""
        move = self.env["account.move"].create({
            "move_type": "entry", "journal_id": journal.id, "date": date, "ref": "ZZ-ENTRY",
            "line_ids": [Command.create({
                "name": "ZZ line", "account_id": acc.id, "debit": debit, "credit": credit,
                "partner_id": partner.id if partner else False}) for acc, debit, credit, partner in lines],
        })
        move.action_post()
        return move

    def _export(self, journals=None):
        return self.env["bmd.export"].create({
            "company_id": self.company.id, "date_from": PERIOD[0], "date_to": PERIOD[1],
            "journal_ids": [Command.set((journals or self.journals).ids)]})

    def _rows(self, export):
        return parse(export._build()["data"])

    def _findings(self, export, severity):
        return [f.message for f in export.finding_ids if f.severity == severity]

    def _errors(self, export):
        export.action_check()
        return self._findings(export, "error")

    def _mail_counts(self):
        return self.env["mail.mail"].search_count([]), self.env["mail.notification"].search_count([])

    def _user(self, login, group):
        return self.env["res.users"].with_context(no_reset_password=True, mail_notrack=True).create({
            "name": login, "login": login,
            "group_ids": [Command.set([self.env.ref("base.group_user").id, self.env.ref(group).id])]})

    # ------------------------------------------------------------------
    # document types
    # ------------------------------------------------------------------

    def test_tax_invoice_is_one_gross_row(self):
        move = self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        rows = self._rows(self._export())
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            (row["satzart"], row["konto"], row["gKonto"], row["belegnr"], row["belegdatum"]),
            ("0", "99981100", "99984000", move.name, "15.03.2033"))
        self.assertEqual(
            (row["buchcode"], row["betrag"], row["steuercode"], row["prozent"], row["steuer"], row["buchsymbol"]),
            ("1", "120,00", "1", "20", "20,00", "AR"))
        self.assertEqual((row["fwbetrag"], row["waehrung"]), ("", ""))

    def test_credit_note_changes_the_code_not_the_sign(self):
        self._invoice("out_refund", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        row = self._rows(self._export())[0]
        self.assertEqual(
            (row["konto"], row["gKonto"], row["buchcode"], row["betrag"], row["steuer"]),
            ("99981100", "99984000", "2", "120,00", "20,00"))

    def test_vendor_bill(self):
        self._invoice("in_invoice", self.supplier, [(self.expense, 100.0, self.tax_purchase)])
        row = self._rows(self._export())[0]
        self.assertEqual(
            (row["konto"], row["gKonto"], row["buchcode"], row["betrag"], row["steuercode"], row["buchsymbol"]),
            ("99982100", "99985000", "2", "120,00", "2", "ER"))

    def test_payment_booking_on_personal_account(self):
        self._entry(self.j_bank, [
            (self.bank, 120.0, 0.0, None), (self.rec_customer, 0.0, 120.0, self.customer)])
        row = self._rows(self._export())[0]
        self.assertEqual(
            (row["konto"], row["gKonto"], row["buchcode"], row["betrag"], row["steuercode"], row["steuer"]),
            ("99981100", "99981800", "2", "120,00", "", ""))

    def test_plain_bank_booking(self):
        self._entry(self.j_bank, [(self.expense, 10.0, 0.0, None), (self.bank, 0.0, 10.0, None)])
        row = self._rows(self._export())[0]
        self.assertEqual(
            (row["konto"], row["gKonto"], row["buchcode"], row["betrag"], row["buchsymbol"]),
            ("99985000", "99981800", "1", "10,00", "BK"))

    def test_manual_entry_is_split_into_rows(self):
        move = self._entry(self.j_misc, [
            (self.revenue, 100.0, 0.0, None), (self.bank, 0.0, 60.0, None), (self.expense, 0.0, 40.0, None)])
        rows = self._rows(self._export())
        self.assertEqual([(r["konto"], r["gKonto"], r["betrag"]) for r in rows], [
            ("99984000", "99981800", "60,00"), ("99984000", "99985000", "40,00")])
        self.assertEqual({r["belegnr"] for r in rows}, {move.name})

    def test_invoice_with_two_tax_rates_gives_one_row_per_rate(self):
        self._invoice("out_invoice", self.customer, [
            (self.revenue, 100.0, self.tax_sale), (self.revenue_10, 50.0, self.tax_sale_10)])
        rows = self._rows(self._export())
        self.assertEqual(
            [(r["konto"], r["gKonto"], r["betrag"], r["steuercode"], r["prozent"], r["steuer"]) for r in rows],
            [("99981100", "99984000", "120,00", "1", "20", "20,00"),
             ("99981100", "99984010", "55,00", "3", "10", "5,00")])

    def test_foreign_currency_invoice(self):
        self._invoice(
            "out_invoice", self.customer_foreign, [(self.revenue, 100.0, self.tax_sale)], currency=self.usd)
        row = self._rows(self._export())[0]
        # 1 EUR = 2 USD: the file carries the company currency, the foreign amount only as an addition
        self.assertEqual(
            (row["betrag"], row["steuer"], row["fwbetrag"], row["waehrung"]),
            ("60,00", "10,00", "120,00", "USD"))

    def test_foreign_currency_without_columns_warns(self):
        self._invoice(
            "out_invoice", self.customer_foreign, [(self.revenue, 100.0, self.tax_sale)], currency=self.usd)
        self.company.bmd_booking_columns = "konto,gkonto:gKonto,belegnr,buchcode,betrag"
        export = self._export()
        export.action_check()
        self.assertEqual(export.state, "checked")
        self.assertTrue(any("foreign currency" in m for m in self._findings(export, "warning")))
        self.assertEqual(list(self._rows(export)[0]), ["konto", "gKonto", "belegnr", "buchcode", "betrag"])

    def test_tax_rounding_is_allocated_to_the_cent(self):
        move = self._invoice("out_invoice", self.customer, [
            (self.revenue, 0.33, self.tax_sale), (self.revenue_10, 0.33, self.tax_sale),
            (self.revenue, 0.33, self.tax_sale)])
        export = self._export()
        export.action_check()
        self.assertEqual(export.state, "checked", self._findings(export, "error"))
        rows = self._rows(export)
        self.assertAlmostEqual(sum(number(r["betrag"]) for r in rows), move.amount_total, 2)
        self.assertAlmostEqual(sum(number(r["steuer"]) for r in rows), move.amount_tax, 2)

    # ------------------------------------------------------------------
    # checks
    # ------------------------------------------------------------------

    def test_clean_export_passes_the_check(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        self._entry(self.j_bank, [(self.expense, 10.0, 0.0, None), (self.bank, 0.0, 10.0, None)])
        export = self._export()
        export.action_check()
        self.assertEqual((export.state, export.error_count, export.warning_count), ("checked", 0, 0))
        self.assertEqual((export.move_count, export.row_count), (2, 2))
        self.assertEqual((export.file_debit, export.file_credit), (130.0, 130.0))
        self.assertEqual((export.odoo_debit, export.odoo_credit), (130.0, 130.0))
        self.assertTrue(export.checked_checksum)
        self.assertFalse(self.env["account.move"].search([("bmd_export_id", "=", export.id)]))

    def test_unbalanced_move_is_an_error(self):
        move = self._entry(self.j_misc, [(self.revenue, 10.0, 0.0, None), (self.expense, 0.0, 10.0, None)])
        line = move.line_ids.filtered(lambda l: l.account_id == self.revenue)
        self.env.cr.execute("UPDATE account_move_line SET balance = balance + 1 WHERE id = %s", (line.id,))
        self.env.invalidate_all()
        export = self._export()
        errors = self._errors(export)
        self.assertTrue(any("not balanced" in m for m in errors), errors)
        self.assertEqual(export.state, "draft")

    def test_personal_item_on_collective_account_is_an_error(self):
        self._invoice("out_invoice", self.customer_collective, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        errors = self._errors(export)
        self.assertTrue(any("collective account" in m for m in errors), errors)
        self.assertEqual(export.state, "draft")

    def test_personal_item_without_partner_is_an_error(self):
        self._entry(self.j_misc, [(self.rec_customer, 10.0, 0.0, None), (self.revenue, 0.0, 10.0, None)])
        errors = self._errors(self._export())
        self.assertTrue(any("without a partner" in m for m in errors), errors)

    def test_journal_without_symbol_is_an_error(self):
        self._entry(self.j_misc, [(self.revenue, 10.0, 0.0, None), (self.expense, 0.0, 10.0, None)])
        self._entry(self.j_misc, [(self.revenue, 20.0, 0.0, None), (self.expense, 0.0, 20.0, None)])
        self.j_misc.bmd_symbol = False
        errors = self._errors(self._export())
        self.assertEqual(len([m for m in errors if "booking symbol" in m]), 1, errors)

    def test_tax_without_code_is_an_error_only_when_used(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        self.assertEqual(self._errors(self._export()), [])
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_nocode)])
        errors = self._errors(self._export())
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("ZZ sale no code", errors[0])

    def test_account_without_code_is_an_error(self):
        nameless = self.env["account.account"].create({
            "code": "99985900", "name": "ZZ nameless", "account_type": "expense"})
        self._entry(self.j_misc, [(nameless, 10.0, 0.0, None), (self.revenue, 0.0, 10.0, None)])
        self.env.cr.execute("UPDATE account_account SET code_store = NULL WHERE id = %s", (nameless.id,))
        self.env.invalidate_all()
        errors = self._errors(self._export())
        self.assertTrue(any("has no code" in m for m in errors), errors)

    def test_entries_of_other_states_and_periods_are_left_out(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)], post=False)
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)], date="2034-01-10")
        export = self._export()
        export.action_check()
        self.assertEqual((export.move_count, export.row_count), (0, 0))

    def test_locked_period_is_a_warning(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        # set directly: the regular write refuses while the cloned database has unreconciled bank lines
        self.env.cr.execute("UPDATE res_company SET fiscalyear_lock_date = '2033-12-31' WHERE id = %s", (self.company.id,))
        self.env.invalidate_all()
        export = self._export()
        export.action_check()
        self.assertEqual(export.state, "checked")
        self.assertTrue(any("locked" in m for m in self._findings(export, "warning")))

    def test_zero_amount_items_are_counted_not_exported(self):
        self._entry(self.j_misc, [
            (self.revenue, 10.0, 0.0, None), (self.expense, 0.0, 10.0, None), (self.bank, 0.0, 0.0, None)])
        export = self._export()
        export.action_check()
        self.assertEqual((export.zero_line_count, export.row_count, export.state), (1, 1, "checked"))
        rows = self._rows(export)
        self.assertNotIn("99981800", {r["konto"] for r in rows} | {r["gKonto"] for r in rows})

    def test_sum_control_catches_a_changed_amount(self):
        self._entry(self.j_misc, [(self.revenue, 10.0, 0.0, None), (self.expense, 0.0, 10.0, None)])
        export = self._export()
        original = type(export)._pair

        def tampered(this, move, gross, findings):
            rows = original(this, move, gross, findings)
            rows[0]["amount"] += 1
            return rows

        with patch.object(type(export), "_pair", tampered):
            errors = self._errors(export)
        self.assertTrue(any("Control total" in m for m in errors), errors)
        self.assertEqual(export.state, "draft")

    def test_sum_control_catches_a_changed_format(self):
        self._entry(self.j_misc, [(self.revenue, 10.0, 0.0, None), (self.expense, 0.0, 10.0, None)])
        export = self._export()
        original = type(export)._format_row

        def tampered(this, row, company, decimals):
            values = original(this, row, company, decimals)
            values["betrag"] = "10,01"
            return values

        with patch.object(type(export), "_format_row", tampered):
            errors = self._errors(export)
        self.assertTrue(any("changed when formatted" in m for m in errors), errors)

    # ------------------------------------------------------------------
    # workflow
    # ------------------------------------------------------------------

    def test_export_needs_a_clean_check(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        with self.assertRaises(UserError):
            export.action_export()
        self.j_sale.bmd_symbol = False
        export.action_check()
        self.assertEqual(export.state, "draft")
        with self.assertRaises(UserError):
            export.action_export()

    def test_export_marks_moves_and_stores_the_file(self):
        move = self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        domain = [("model", "=", "account.move"), ("res_id", "=", move.id)]
        messages = self.env["mail.message"].search_count(domain)
        mails = self._mail_counts()
        export = self._export()
        export.action_check()
        export.action_export()
        self.assertEqual(export.state, "exported")
        self.assertEqual(move.bmd_export_id, export)
        self.assertTrue(move.bmd_export_date)
        self.assertFalse(move.is_manually_modified)
        self.assertEqual(move.state, "posted")
        self.assertEqual(export.attachment_id.res_id, export.id)
        self.assertEqual(len(parse(export.attachment_id.raw)), 1)
        self.assertEqual(self.env["mail.message"].search_count(domain), messages)
        self.assertEqual(self._mail_counts(), mails)
        self.assertEqual(export.action_download()["type"], "ir.actions.act_url")
        with self.assertRaises(UserError):
            export.action_export()
        with self.assertRaises(UserError):
            export.write({"date_to": "2033-06-30"})
        with self.assertRaises(UserError):
            export.unlink()

    def test_changed_data_after_check_blocks_the_export(self):
        move = self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        export.action_check()
        self.j_sale.bmd_symbol = "XX"
        with self.assertRaises(UserError):
            export.action_export()
        self.assertFalse(move.bmd_export_id)

    def test_changing_the_selection_resets_the_check(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        export.action_check()
        export.date_to = "2033-06-30"
        self.assertEqual(export.state, "draft")
        self.assertFalse(export.finding_ids)

    def test_duplicate_protection(self):
        move = self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        other = self._invoice("out_invoice", self.customer, [(self.revenue, 50.0, self.tax_sale)])
        first = self._export(self.j_sale)
        first.action_check()
        first.action_export()
        move_two = self._entry(self.j_misc, [(self.revenue, 10.0, 0.0, None), (self.expense, 0.0, 10.0, None)])
        second = self._export()
        second.action_check()
        self.assertEqual((second.duplicate_count, second.move_count), (2, 1))
        names = {r["belegnr"] for r in self._rows(second)}
        self.assertEqual(names, {move_two.name})
        self.assertTrue(move.bmd_export_id and other.bmd_export_id)
        self.assertEqual(second.state, "checked")

    def test_revert(self):
        move = self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        export.action_check()
        export.action_export()
        attachment = export.attachment_id
        clerk = self._user("zz_clerk_bmd", "account.group_account_invoice")
        with self.assertRaises(AccessError):
            export.with_user(clerk).action_revert()
        self.assertEqual(export.state, "exported")
        manager = self._user("zz_manager_bmd", "account.group_account_manager")
        mails = self._mail_counts()
        export.with_user(manager).action_revert()
        self.assertEqual(export.state, "draft")
        self.assertFalse(move.bmd_export_id)
        self.assertFalse(move.bmd_export_date)
        self.assertFalse(move.is_manually_modified)
        self.assertFalse(attachment.exists())
        self.assertIn("zz_manager_bmd", export.revert_log)
        self.assertEqual(self._mail_counts(), mails)
        with self.assertRaises(UserError):
            export.action_revert()
        # the entry can be exported again
        export.action_check()
        export.action_export()
        self.assertEqual(move.bmd_export_id, export)

    def test_booking_settings_are_validated(self):
        with self.assertRaises(ValidationError):
            self.company.bmd_booking_columns = "konto,gkonto,betrag,buchcode,bogus"
        with self.assertRaises(ValidationError):
            self.company.bmd_booking_columns = "konto,betrag"
        with self.assertRaises(ValidationError):
            self.company.bmd_booking_delimiter = ","

    # ------------------------------------------------------------------
    # file format
    # ------------------------------------------------------------------

    def test_file_is_deterministic(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        self._invoice("in_invoice", self.supplier, [(self.expense, 33.33, self.tax_purchase)])
        self._entry(self.j_misc, [
            (self.revenue, 100.0, 0.0, None), (self.bank, 0.0, 60.0, None), (self.expense, 0.0, 40.0, None)])
        first, second = self._export(), self._export()
        self.assertEqual(first._build()["data"], second._build()["data"])
        first.action_check()
        first.action_export()
        data = first.attachment_id.raw
        self.assertEqual(data, first._build()["data"])
        first.with_user(self._user("zz_manager_bmd", "account.group_account_manager")).action_revert()
        first.action_check()
        first.action_export()
        self.assertEqual(first.attachment_id.raw, data)
        self.assertEqual(first._build()["data"], data)

    def test_file_layout(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        move = self.env["account.move"].search([("journal_id", "=", self.j_sale.id)])
        data = self._export()._build()["data"]
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        lines = data.decode("utf-8-sig").split("\r\n")
        self.assertEqual(lines[0], (
            "satzart;konto;gKonto;belegnr;belegdatum;steuercode;buchcode;betrag;prozent;steuer;fwbetrag;"
            "fwsteuer;waehrung;text;buchsymbol"))
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[2], "")
        self.assertTrue(lines[1].startswith("0;99981100;99984000;%s;15.03.2033;1;1;120,00;20;20,00;" % move.name))
        self.assertEqual(lines[1].count(";"), 14)

    def test_configurable_format(self):
        move = self._invoice("out_refund", self.customer, [(self.revenue, 100.5, self.tax_sale)])
        self.company.write({
            "bmd_booking_delimiter": "|", "bmd_booking_decimal_sep": ".", "bmd_booking_date_format": "%Y%m%d",
            "bmd_amount_mode": "signed", "bmd_belegnr_mode": "digits", "bmd_booking_encoding": "cp1252",
            "bmd_booking_columns": "konto,gkonto,belegnr,belegdatum,buchdatum,periode,buchcode,betrag,extbelegnr"})
        data = self._export()._build()["data"]
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
        row = parse(data, "|", "cp1252")[0]
        self.assertEqual(row["konto"], "99981100")
        self.assertEqual(row["belegnr"], move.name.split("/")[-1])
        self.assertEqual((row["belegdatum"], row["buchdatum"], row["periode"]), ("20330315", "20330315", "03"))
        # the personal account of a credit note is on the credit side, which signed mode shows by the sign
        self.assertEqual((row["buchcode"], row["betrag"]), ("2", "-120.60"))
        self.assertEqual(row["extbelegnr"], "ZZ-REF")

    def test_lines_mode_exports_every_item(self):
        self.company.bmd_tax_mode = "lines"
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_nocode)])
        export = self._export()
        export.action_check()
        self.assertEqual(export.state, "checked", self._findings(export, "error"))
        rows = self._rows(export)
        self.assertEqual(
            [(r["konto"], r["gKonto"], r["betrag"], r["steuercode"]) for r in rows],
            [("99981100", "99984000", "100,00", ""), ("99981100", "99983500", "13,00", "")])
        self.assertEqual((export.file_debit, export.file_credit, export.odoo_debit), (113.0, 113.0, 113.0))

    # ------------------------------------------------------------------
    # hardening
    # ------------------------------------------------------------------

    def test_discount_line_is_netted_into_one_row(self):
        move = self._invoice("out_invoice", self.customer, [
            (self.revenue, 159.0, self.tax_sale), (self.revenue, -25.0, self.tax_sale)])
        export = self._export()
        export.action_check()
        self.assertEqual(export.state, "checked", self._findings(export, "error"))
        rows = self._rows(export)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["betrag"], rows[0]["steuer"]), ("160,80", "26,80"))
        self.assertAlmostEqual(number(rows[0]["betrag"]), move.amount_total, 2)

    def test_vendor_bill_with_discount_line_and_tax_sum(self):
        self._invoice("in_invoice", self.supplier, [
            (self.expense, 100.0, self.tax_purchase), (self.expense, -20.0, self.tax_purchase)])
        export = self._export()
        export.action_check()
        self.assertEqual(export.state, "checked", self._findings(export, "error"))
        rows = self._rows(export)
        self.assertEqual([(r["betrag"], r["steuer"], r["buchcode"]) for r in rows], [("96,00", "16,00", "2")])

    def test_netted_out_group_is_counted_not_exported(self):
        self._invoice("out_invoice", self.customer, [
            (self.revenue, 50.0, self.tax_sale), (self.revenue, -50.0, self.tax_sale),
            (self.revenue_10, 10.0, self.tax_sale_10)])
        export = self._export()
        export.action_check()
        self.assertEqual(export.state, "checked", self._findings(export, "error"))
        self.assertEqual([r["betrag"] for r in self._rows(export)], ["11,00"])
        self.assertEqual(export.zero_line_count, 1)

    def test_early_payment_discount_in_mixed_mode(self):
        term = self.env["account.payment.term"].create({
            "name": "ZZ 2/10 net 30", "early_discount": True, "discount_percentage": 2.0, "discount_days": 10,
            "early_pay_discount_computation": "mixed",
            "line_ids": [Command.create({"value": "percent", "value_amount": 100.0, "nb_days": 30})]})
        move = self.env["account.move"].create({
            "move_type": "out_invoice", "partner_id": self.customer.id, "journal_id": self.j_sale.id,
            "invoice_date": DAY, "date": DAY, "invoice_payment_term_id": term.id,
            "invoice_line_ids": [Command.create({
                "name": "ZZ item", "quantity": 1, "price_unit": 100.0, "account_id": self.revenue.id,
                "tax_ids": [Command.set(self.tax_sale.ids)]})]})
        move.action_post()
        export = self._export()
        export.action_check()
        self.assertEqual(export.state, "checked", self._findings(export, "error"))
        self.assertAlmostEqual(export.file_debit, export.odoo_debit, 2)
        self.assertAlmostEqual(sum(number(r["steuer"]) for r in self._rows(export) if r["steuer"]), move.amount_tax, 2)

    def test_negative_percent_tax_exports_the_absolute_rate(self):
        tax = self.tax_purchase.copy({"name": "ZZ reverse charge", "amount": -20.0, "bmd_steuercode": "9"})
        rate = self.env["bmd.export"]._tax_code(type("Item", (), {"taxes": tax})())
        self.assertEqual(rate, ("9", 20.0))

    def test_long_texts_are_reported_not_cut_silently(self):
        long_ref = "R" * 30
        move = self._entry(self.j_misc, [
            (self.revenue, 10.0, 0.0, None), (self.expense, 0.0, 10.0, None)])
        move.line_ids.write({"name": "T" * 70})
        move.write({"ref": long_ref})
        self.company.bmd_booking_columns += ",extbelegnr"
        export = self._export()
        export.action_check()
        warnings = self._findings(export, "warning")
        self.assertTrue(any("longer than 50" in m for m in warnings), warnings)
        self.assertTrue(any("longer than 20" in m for m in warnings), warnings)
        row = self._rows(export)[0]
        self.assertEqual((len(row["text"]), len(row["extbelegnr"])), (50, 20))

    def test_document_date_in_another_month_warns_without_period_column(self):
        move = self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        move.button_draft()
        move.write({"invoice_date": "2033-02-20", "date": DAY})
        move.action_post()
        export = self._export()
        export.action_check()
        self.assertTrue(any("another month" in m for m in self._findings(export, "warning")))
        self.company.bmd_booking_columns += ",periode"
        export.action_check()
        self.assertFalse(any("another month" in m for m in self._findings(export, "warning")))

    def test_hard_lock_date_is_reported(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        export.action_check()
        self.assertFalse(any("locked" in m for m in self._findings(export, "warning")))
        self.env.cr.execute("UPDATE res_company SET hard_lock_date = '2033-12-31' WHERE id = %s", (self.company.id,))
        self.env.invalidate_all()
        export.action_check()
        self.assertTrue(any("locked" in m for m in self._findings(export, "warning")))
        self.assertEqual(export.state, "checked")
        export.action_export()
        self.assertEqual(export.state, "exported")

    def test_csv_injection_is_neutralized(self):
        move = self._entry(self.j_misc, [(self.revenue, 10.0, 0.0, None), (self.expense, 0.0, 10.0, None)])
        move.line_ids.write({"name": "=HYPERLINK(\"http://x\")"})
        self.customer.name = "+43 1 234"
        export = self._export()
        row = self._rows(export)[0]
        self.assertEqual(row["text"], "'=HYPERLINK(\"http://x\")")
        self.assertEqual(row["betrag"], "10,00")

    def test_export_mark_cannot_be_reset_by_users(self):
        move = self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        export.action_check()
        export.action_export()
        for group in ("account.group_account_manager", "account.group_account_invoice"):
            user = self._user("zz_mark_" + group.split("_")[-1], group)
            with self.assertRaises(AccessError):
                move.with_user(user).write({"bmd_export_id": False})
            with self.assertRaises(AccessError):
                move.with_user(user).write({"bmd_export_date": False})
        self.assertEqual(move.bmd_export_id, export)
        with self.assertRaises(AccessError):
            self.env["account.move"].with_user(self._user("zz_mark_new", "account.group_account_manager")).create({
                "move_type": "entry", "journal_id": self.j_misc.id, "bmd_export_id": export.id})

    def test_reset_to_draft_logs_a_hint_for_exported_entries(self):
        move = self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        export.action_check()
        export.action_export()
        mails = self._mail_counts()
        move.button_draft()
        self.assertIn("BMD", move.message_ids[:1].body)
        self.assertEqual(self._mail_counts(), mails)
        self.assertEqual(move.bmd_export_id, export)

    def test_revert_is_for_managers_without_a_view_bypass(self):
        self._invoice("out_invoice", self.customer, [(self.revenue, 100.0, self.tax_sale)])
        export = self._export()
        export.action_check()
        export.action_export()
        clerk = self._user("zz_clerk_two", "account.group_account_user")
        with self.assertRaises(AccessError):
            export.with_user(clerk).action_revert()
        self.assertEqual(export.state, "exported")

    def test_multi_company_rules(self):
        other = self.env["res.company"].create({"name": "ZZ Other company"})
        export_other = self.env["bmd.export"].with_company(other).create({
            "company_id": other.id, "date_from": PERIOD[0], "date_to": PERIOD[1]})
        own = self._export()
        manager = self._user("zz_manager_mc", "account.group_account_manager")
        manager.write({"company_ids": [Command.set(self.company.ids)], "company_id": self.company.id})
        visible = self.env["bmd.export"].with_user(manager).search([("id", "in", (own + export_other).ids)])
        self.assertEqual(visible, own)
        with self.assertRaises(AccessError):
            export_other.with_user(manager).read(["state"])
        with self.assertRaises(AccessError):
            export_other.with_user(manager).action_check()
        finding = self.env["bmd.export.finding"].search([("export_id", "=", export_other.id)])
        self.assertFalse(finding.with_user(manager).search([("export_id", "=", export_other.id)]))

    def test_check_without_entries_stays_in_draft_with_a_hint(self):
        export = self._export()
        self.assertIn("check", export.hint.lower())
        export.action_check()
        self.assertEqual((export.state, export.row_count), ("draft", 0))
        self.assertIn("nothing", export.hint.lower())
        with self.assertRaises(UserError):
            export.action_export()

    def test_default_period_is_the_previous_month(self):
        defaults = self.env["bmd.export"].default_get(["date_from", "date_to"])
        self.assertEqual(defaults["date_from"].day, 1)
        self.assertEqual((defaults["date_to"] + timedelta(days=1)).day, 1)
        self.assertLess(defaults["date_to"], date.today())
