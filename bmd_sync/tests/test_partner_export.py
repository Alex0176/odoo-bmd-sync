from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install")
class TestPartnerExport(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # These tests set the account of each partner themselves.
        cls.env = cls.env(context=dict(cls.env.context, bmd_no_personal_accounts=True))
        cls.company = cls.env.company
        cls.company.write({
            "bmd_debitor_from": 981001, "bmd_debitor_to": 981999,
            "bmd_kreditor_from": 982001, "bmd_kreditor_to": 982999,
        })
        Account = cls.env["account.account"]
        cls.collective_rec = Account.create({
            "name": "ZZ collective receivable", "code": "981000", "account_type": "asset_receivable",
            "bmd_collective": True})
        cls.collective_pay = Account.create({
            "name": "ZZ collective payable", "code": "982000", "account_type": "liability_payable",
            "bmd_collective": True})
        cls.austria = cls.env.ref("base.at")
        france = cls.env.ref("base.fr")
        cls.other_eu = france if cls.company.country_id != france else cls.env.ref("base.it")

    def _account(self, code, account_type):
        return self.env["account.account"].create({
            "name": "ZZ " + code, "code": code, "account_type": account_type})

    def _customer(self, name, code="981001", **vals):
        values = {
            "name": name, "customer_rank": 1, "street": "ZZ Teststrasse 1", "zip": "1010", "city": "ZZ Stadt",
            "country_id": self.austria.id,
            "property_account_receivable_id": self._account(code, "asset_receivable").id,
        }
        values.update(vals)
        return self.env["res.partner"].create(values)

    def _supplier(self, name, code="982001", **vals):
        values = {
            "name": name, "supplier_rank": 1, "street": "ZZ Teststrasse 2", "zip": "1010", "city": "ZZ Stadt",
            "country_id": self.austria.id, "vat": "ATU00000000",
            "property_account_payable_id": self._account(code, "liability_payable").id,
        }
        values.update(vals)
        return self.env["res.partner"].with_context(no_vat_validation=True).create(values)

    def _export(self, partners, **vals):
        values = {"company_id": self.company.id, "partner_ids": [(6, 0, partners.ids)]}
        values.update(vals)
        return self.env["bmd.partner.export"].create(values)

    def _messages(self, export, level):
        return export.finding_ids.filtered(lambda f: f.level == level).mapped("message")

    def test_collective_account_is_error(self):
        partner = self.env["res.partner"].create({
            "name": "ZZ Collective", "customer_rank": 1,
            "property_account_receivable_id": self.collective_rec.id})
        export = self._export(partner)
        export.action_check()
        self.assertEqual(export.error_count, 1)
        self.assertEqual(export.state, "draft")
        self.assertIn("personal account", self._messages(export, "error")[0])
        with self.assertRaises(UserError):
            export.action_export()

    def test_no_name_is_error(self):
        partner = self._customer("ZZ Nameless")
        self.env.cr.execute("UPDATE res_partner SET name = NULL, type = 'other' WHERE id = %s", (partner.id,))
        partner.invalidate_recordset()
        export = self._export(partner)
        export.action_check()
        self.assertTrue(any("no name" in m for m in self._messages(export, "error")))
        self.assertEqual(export.state, "draft")

    def test_duplicate_account_number_is_error(self):
        first = self._customer("ZZ First")
        second = self._customer("ZZ Second", code="981002")
        second.property_account_receivable_id = first.property_account_receivable_id
        export = self._export(first | second)
        export.action_check()
        self.assertEqual(export.error_count, 2)
        self.assertTrue(all("several partners" in m for m in self._messages(export, "error")))
        self.assertEqual(export.state, "draft")

    def test_number_outside_range_is_warning(self):
        partner = self._customer("ZZ Outside", code="981500")
        self.company.bmd_debitor_to = 981400
        export = self._export(partner)
        export.action_check()
        self.assertEqual(export.state, "checked")
        self.assertEqual(export.error_count, 0)
        self.assertTrue(any("outside the range" in m for m in self._messages(export, "warning")))
        self.assertEqual(export.line_count, 1)

    def test_incomplete_address_is_warning(self):
        partner = self._customer("ZZ Incomplete", street=False, country_id=False)
        export = self._export(partner)
        export.action_check()
        self.assertEqual(export.state, "checked")
        messages = self._messages(export, "warning")
        self.assertEqual(len(messages), 1)
        self.assertIn("street", messages[0])
        self.assertIn("country", messages[0])

    def test_eu_supplier_without_vat_warns(self):
        foreign = self._supplier("ZZ Foreign", country_id=self.other_eu.id, vat=False)
        domestic = self._supplier("ZZ Domestic", code="982002", country_id=self.company.country_id.id, vat=False)
        with_vat = self._supplier("ZZ Foreign Vat", code="982003", country_id=self.other_eu.id, vat="XX123")
        export = self._export(foreign | domestic | with_vat)
        export.action_check()
        warned = export.finding_ids.filtered(lambda f: "VAT ID" in f.message).partner_id
        self.assertEqual(warned, foreign)
        self.assertEqual(export.state, "checked")

    def test_export_requires_check(self):
        export = self._export(self._customer("ZZ Unchecked"))
        with self.assertRaises(UserError):
            export.action_export()
        export.action_check()
        export.action_export()
        self.assertEqual(export.state, "exported")
        with self.assertRaises(UserError):
            export.action_export()

    def test_changing_selection_after_check_resets_state(self):
        export = self._export(self._customer("ZZ Reset"))
        export.action_check()
        self.assertEqual(export.state, "checked")
        export.mode = "all"
        self.assertEqual(export.state, "draft")
        self.assertFalse(export.line_ids)
        with self.assertRaises(UserError):
            export.action_export()

    def test_exported_export_cannot_be_changed(self):
        export = self._export(self._customer("ZZ Frozen"))
        export.action_check()
        export.action_export()
        with self.assertRaises(UserError):
            export.mode = "all"

    def test_check_does_not_touch_partners(self):
        partner = self._customer("ZZ Untouched")
        before = (partner.write_date, partner.property_account_receivable_id)
        export = self._export(partner)
        export.action_check()
        partner.invalidate_recordset()
        self.assertEqual((partner.write_date, partner.property_account_receivable_id), before)
        self.assertFalse(self.env["bmd.partner.export.state"].search([("partner_id", "=", partner.id)]))

    def test_unchanged_data_is_not_exported_again(self):
        partner = self._customer("ZZ Stable")
        first = self._export(partner)
        first.action_check()
        self.assertEqual(first.line_count, 1)
        first.action_export()
        second = self._export(partner)
        second.action_check()
        self.assertEqual(second.line_count, 0)
        with self.assertRaises(UserError):
            second.action_export()
        everything = self._export(partner, mode="all")
        everything.action_check()
        self.assertEqual(everything.line_count, 1)

    def test_changed_name_is_exported_again(self):
        partner = self._customer("ZZ Before")
        first = self._export(partner)
        first.action_check()
        first.action_export()
        partner.name = "ZZ After"
        second = self._export(partner)
        second.action_check()
        self.assertEqual(second.line_count, 1)
        second.action_export()
        third = self._export(partner)
        third.action_check()
        self.assertEqual(third.line_count, 0)
        state = self.env["bmd.partner.export.state"].search([("partner_id", "=", partner.id)])
        self.assertEqual(len(state), 1)
        self.assertEqual(state.export_id, second)

    def test_csv_content_and_encoding(self):
        partner = self._customer("ZZ Müller & Söhne; GmbH", zip="1010", city="Wien")
        export = self._export(partner)
        export.action_check()
        export.action_export()
        raw = export.attachment_id.raw
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        lines = raw.decode("utf-8-sig").split("\r\n")
        self.assertEqual(lines[0], "Kontonummer;Matchcode;Name;Strasse;Postleitzahl;Ort;Staat;UID-Nummer")
        self.assertEqual(
            lines[1], '981001;ZZ MÜLLER;"ZZ Müller & Söhne; GmbH";ZZ Teststrasse 1;1010;Wien;AT;')
        self.assertEqual(lines[2], "")
        self.assertEqual(export.attachment_id.res_id, export.id)

    def test_csv_options(self):
        partner = self._customer("ZZ Options", email="zz@example.com")
        export = self._export(
            partner, delimiter="\t", encoding="cp1252", include_header=False, extra_columns="email, kind")
        export.action_check()
        export.action_export()
        text = export.attachment_id.raw.decode("cp1252")
        self.assertEqual(
            text, "981001\tZZ OPTIONS\tZZ Options\tZZ Teststrasse 1\t1010\tZZ Stadt\tAT\t\tzz@example.com\tD\r\n")

    def test_unencodable_value_is_reported(self):
        export = self._export(self._customer("ZZ 中文"), encoding="cp1252")
        export.action_check()
        with self.assertRaises(UserError):
            export.action_export()
        self.assertEqual(export.state, "checked")

    def test_unknown_extra_column_is_rejected(self):
        with self.assertRaises(ValidationError):
            self._export(self._customer("ZZ Columns"), extra_columns="shoe_size")

    def test_customer_and_supplier_get_own_rows(self):
        partner = self._customer("ZZ Both", supplier_rank=1)
        partner.property_account_payable_id = self._account("982001", "liability_payable")
        export = self._export(partner)
        export.action_check()
        self.assertEqual(export.error_count, 0)
        self.assertEqual(export.line_count, 2)
        export.action_export()
        rows = export.attachment_id.raw.decode("utf-8-sig").split("\r\n")
        self.assertEqual(sorted(row.split(";")[0] for row in rows[1:] if row), ["981001", "982001"])
        states = self.env["bmd.partner.export.state"].search([("partner_id", "=", partner.id)])
        self.assertEqual(sorted(states.mapped("kind")), ["customer", "supplier"])

    def test_scope_limits_kinds(self):
        partner = self._customer("ZZ Scope", supplier_rank=1)
        partner.property_account_payable_id = self._account("982001", "liability_payable")
        export = self._export(partner, partner_scope="supplier")
        export.action_check()
        self.assertEqual(export.line_ids.mapped("kind"), ["supplier"])

    def test_child_contact_exports_commercial_partner_once(self):
        parent = self._customer("ZZ Parent")
        child = self.env["res.partner"].create({
            "name": "ZZ Child", "parent_id": parent.id, "type": "contact", "customer_rank": 1})
        export = self._export(parent | child)
        export.action_check()
        self.assertEqual(export.line_ids.partner_id, parent)
        self.assertEqual(export.line_count, 1)

    def test_field_limit_warning_names_no_german_column(self):
        partner = self._customer("ZZ " + "N" * 40)
        export = self._export(partner)
        export.action_check()
        messages = self._messages(export, "warning")
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("Name has"), messages)

    def test_archived_partner_with_postings_is_found(self):
        partner = self._customer("ZZ Archived")
        receivable = partner.property_account_receivable_id
        revenue = self._account("981700", "income")
        journal = self.env["account.journal"].create({
            "name": "ZZ misc", "code": "ZZX", "type": "general", "company_id": self.company.id})
        move = self.env["account.move"].create({
            "move_type": "entry", "journal_id": journal.id, "date": "2033-03-15",
            "line_ids": [
                (0, 0, {"name": "ZZ", "account_id": receivable.id, "debit": 10.0, "partner_id": partner.id}),
                (0, 0, {"name": "ZZ", "account_id": revenue.id, "credit": 10.0}),
            ]})
        move.action_post()
        partner.active = False
        export = self._export(self.env["res.partner"], partner_scope="customer")
        export.action_check()
        self.assertIn(partner, export.line_ids.partner_id)
        self.assertTrue(any("archived" in m for m in self._messages(export, "warning")))
        other = self._customer("ZZ Archived without postings", code="981003")
        other.active = False
        export.action_check()
        self.assertNotIn(other, export.line_ids.partner_id)

    def test_empty_check_stays_draft_and_explains_why(self):
        export = self._export(self._customer("ZZ Empty"))
        self.assertIn("Run the check", export.hint)
        export.action_check()
        export.action_export()
        again = self._export(self.env["res.partner"].browse(export.partner_ids.ids), mode="changed")
        again.action_check()
        self.assertEqual((again.state, again.line_count), ("draft", 0))
        self.assertIn("Nothing to export", again.hint)
        with self.assertRaises(UserError):
            again.action_export()
