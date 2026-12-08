import hashlib
import json

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..tools.bmd_csv import write_csv

KIND_FIELDS = {
    "customer": ("asset_receivable", "property_account_receivable_id", "customer_rank"),
    "supplier": ("liability_payable", "property_account_payable_id", "supplier_rank"),
}
# Header names follow the documented personal account fields (see docs/personenkonten-format.md)
BASE_COLUMNS = ["Kontonummer", "Matchcode", "Name", "Strasse", "Postleitzahl", "Ort", "Staat", "UID-Nummer"]
# Not documented for the BMD import: only offered on request, names are an assumption
OPTIONAL_COLUMNS = {
    "phone": "Telefon",
    "email": "E-Mail",
    "website": "Homepage",
    "iban": "IBAN",
    "kind": "Kontoart",
}
# Field lengths of the fixed-width record; only used to warn, values are never cut
FIELD_LIMITS = {
    "Name": 35, "Strasse": 30, "Postleitzahl": 12, "Ort": 20, "UID-Nummer": 15,
    "Telefon": 18, "E-Mail": 50,
}
CHECK_FIELDS = ("company_id", "partner_scope", "partner_ids", "mode", "extra_columns")


class BmdPartnerExport(models.Model):
    _name = "bmd.partner.export"
    _description = "BMD personal account export"
    _order = "id desc"

    name = fields.Char(
        required=True, copy=False,
        default=lambda self: self.env._("Personal accounts %s", fields.Date.today()))
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    partner_scope = fields.Selection(
        [("customer", "Customers"), ("supplier", "Suppliers"), ("both", "Customers and suppliers")],
        string="Partners", required=True, default="both")
    partner_ids = fields.Many2many(
        "res.partner", string="Only these partners",
        help="Leave empty to export every customer/supplier of the company.")
    mode = fields.Selection(
        [("changed", "New or changed since last export"), ("all", "All")],
        required=True, default="changed")
    state = fields.Selection(
        [("draft", "Draft"), ("checked", "Checked"), ("exported", "Exported")],
        default="draft", required=True, readonly=True, copy=False)
    delimiter = fields.Selection(
        [(";", "Semicolon"), ("\t", "Tab"), (",", "Comma")], required=True, default=";",
        help="BMD documentation prefers the tab, because commas and semicolons occur in company names.")
    encoding = fields.Selection(
        [("utf-8-sig", "UTF-8 with BOM"), ("utf-8", "UTF-8"), ("cp1252", "Windows-1252")],
        required=True, default="utf-8-sig")
    include_header = fields.Boolean(
        string="Header row", default=True,
        help="BMD documents the personal account import without a header row. "
             "Switch this off if the import in BMD is set up that way.")
    extra_columns = fields.Char(
        string="Additional columns",
        help="Comma separated keys of columns that are not documented for the BMD import: %s. "
             "Confirm them with the BMD installation first." % ", ".join(OPTIONAL_COLUMNS))
    checked_on = fields.Datetime(readonly=True, copy=False)
    exported_on = fields.Datetime(readonly=True, copy=False)
    attachment_id = fields.Many2one("ir.attachment", readonly=True, copy=False, ondelete="set null")
    line_ids = fields.One2many("bmd.partner.export.line", "export_id", string="Rows to export", copy=False)
    finding_ids = fields.One2many("bmd.partner.export.finding", "export_id", string="Findings", copy=False)
    line_count = fields.Integer(compute="_compute_counts")
    error_count = fields.Integer(compute="_compute_counts")
    warning_count = fields.Integer(compute="_compute_counts")
    hint = fields.Char(compute="_compute_hint")

    @api.depends("line_ids", "finding_ids.level")
    def _compute_counts(self):
        for export in self:
            export.line_count = len(export.line_ids)
            export.error_count = len(export.finding_ids.filtered(lambda f: f.level == "error"))
            export.warning_count = len(export.finding_ids.filtered(lambda f: f.level == "warning"))

    @api.depends("state", "checked_on", "error_count", "line_count", "mode")
    def _compute_hint(self):
        for export in self:
            hint = False
            if export.state == "draft":
                if not export.checked_on:
                    hint = self.env._("Run the check first. Only a checked export can be exported.")
                elif export.error_count:
                    hint = self.env._(
                        "The check found %(count)s errors, so nothing can be exported yet. Fix them (see the "
                        "findings) and run the check again.", count=export.error_count)
                elif not export.line_count:
                    hint = self.env._(
                        "Nothing to export: no new or changed personal accounts. Choose the mode 'All' to export "
                        "every account again.")
            export.hint = hint

    @api.constrains("extra_columns")
    def _check_extra_columns(self):
        for export in self:
            unknown = [key for key in export._extra_keys() if key not in OPTIONAL_COLUMNS]
            if unknown:
                raise ValidationError(self.env._(
                    "Unknown additional columns: %(unknown)s. Possible: %(known)s.",
                    unknown=", ".join(unknown), known=", ".join(OPTIONAL_COLUMNS)))

    def _extra_keys(self):
        self.ensure_one()
        return [key.strip() for key in (self.extra_columns or "").split(",") if key.strip()]

    def write(self, vals):
        if not any(field in vals for field in CHECK_FIELDS):
            return super().write(vals)
        if any(export.state == "exported" for export in self):
            raise UserError(self.env._("An exported file cannot be changed. Create a new export."))
        result = super().write(vals)
        stale = self.filtered(lambda e: e.line_ids or e.finding_ids or e.state != "draft" or e.checked_on)
        if stale:
            # the checked rows and findings no longer match the settings
            stale.line_ids.unlink()
            stale.finding_ids.unlink()
            super(BmdPartnerExport, stale).write({"state": "draft", "checked_on": False})
        return result

    # --- selection ---------------------------------------------------------------------------

    def _candidates(self):
        """Pairs (commercial partner, kind) that act as customer or supplier in this company."""
        self.ensure_one()
        kinds = ("customer", "supplier") if self.partner_scope == "both" else (self.partner_scope,)
        pairs = []
        for kind in kinds:
            rank = KIND_FIELDS[kind][2]
            Partner = self.env["res.partner"].with_company(self.company_id)
            partners = Partner.search([(rank, ">", 0)])
            archived = Partner.with_context(active_test=False).search([(rank, ">", 0), ("active", "=", False)])
            if archived:
                posted = self.env["account.move.line"]._read_group(
                    [("partner_id", "in", archived.ids), ("company_id", "=", self.company_id.id),
                     ("parent_state", "=", "posted"), ("account_id.account_type", "=", KIND_FIELDS[kind][0])],
                    ["partner_id"])
                partners |= Partner.browse([partner.id for (partner,) in posted])
            partners = partners.commercial_partner_id.filtered(
                lambda p: not p.company_id or p.company_id == self.company_id)
            if self.partner_ids:
                partners &= self.partner_ids.commercial_partner_id
            pairs += [(partner, kind) for partner in partners.sorted("id")]
        return pairs

    def _row(self, partner, kind, number):
        self.ensure_one()
        name = (partner.name or "").strip()
        bank = partner.bank_ids[:1]
        values = {
            "Kontonummer": number,
            "Matchcode": name[:10].upper().rstrip(),
            "Name": name,
            "Strasse": " ".join(filter(None, [partner.street, partner.street2])),
            "Postleitzahl": partner.zip or "",
            "Ort": partner.city or "",
            "Staat": partner.country_id.code or "",
            "UID-Nummer": (partner.vat or "").strip(),
            "Telefon": partner.phone or "",
            "E-Mail": partner.email or "",
            "Homepage": partner.website or "",
            "IBAN": bank.acc_number or "",
            "Kontoart": "D" if kind == "customer" else "K",
        }
        columns = BASE_COLUMNS + [OPTIONAL_COLUMNS[key] for key in self._extra_keys()]
        return {column: values[column] for column in columns}

    @staticmethod
    def _hash(row):
        return hashlib.sha256(json.dumps(row, ensure_ascii=False).encode()).hexdigest()

    def _entry_issues(self, partner, kind, entry):
        """Fill the account number and the errors/warnings that depend on the account."""
        company = self.company_id
        account_type, field, _rank = KIND_FIELDS[kind]
        account = partner.with_company(company)[field]
        collective = self.env["res.partner"]._bmd_collective_accounts(company, account_type)
        if not account or account in collective:
            entry["errors"].append(self.env._(
                "No personal account: the partner only has a collective account or none."))
        else:
            number = (account.with_company(company).code or "").strip()
            entry["number"] = number
            if not (number.isdigit() and 5 <= len(number) <= 9):
                entry["errors"].append(self.env._(
                    "Account number %(number)s is not a number of 5 to 9 digits.", number=number))
            else:
                low, high = company._bmd_range(account_type)
                if not low <= int(number) <= high:
                    entry["warnings"].append(self.env._(
                        "Account number %(number)s is outside the range %(low)s - %(high)s of the company.",
                        number=number, low=low, high=high))
        if not (partner.name or "").strip():
            entry["errors"].append(self.env._("The partner has no name."))
        if not partner.active:
            entry["warnings"].append(self.env._("The partner is archived but has postings in this company."))

    def _row_warnings(self, partner, kind, row):
        missing = [label for label, value in (
            (self.env._("street"), row["Strasse"]), (self.env._("postal code"), row["Postleitzahl"]),
            (self.env._("city"), row["Ort"]), (self.env._("country"), row["Staat"])) if not value]
        warnings = []
        if missing:
            warnings.append(self.env._("Incomplete address, missing: %(missing)s.", missing=", ".join(missing)))
        if kind == "supplier" and not row["UID-Nummer"]:
            europe = self.env.ref("base.europe", raise_if_not_found=False)
            country = partner.country_id
            if europe and country in europe.country_ids and country != self.company_id.country_id:
                warnings.append(self.env._("Supplier in another EU country without VAT ID."))
        labels = {
            "Name": self.env._("Name"), "Strasse": self.env._("Street"), "Postleitzahl": self.env._("Postal code"),
            "Ort": self.env._("City"), "UID-Nummer": self.env._("VAT ID"), "Telefon": self.env._("Phone"),
            "E-Mail": self.env._("Email"),
        }
        for column, limit in FIELD_LIMITS.items():
            if column in row and len(row[column]) > limit:
                warnings.append(self.env._(
                    "%(field)s has %(length)s characters, the documented field length is %(limit)s.",
                    field=labels[column], length=len(row[column]), limit=limit))
        return warnings

    # --- actions -----------------------------------------------------------------------------

    def action_check(self):
        """Dry run: build the rows and the findings, change nothing on the partners."""
        self.ensure_one()
        if self.state == "exported":
            raise UserError(self.env._("This export is already done. Create a new one."))
        if self.company_id not in self.env.companies:
            raise UserError(self.env._("Select the company in the company switcher first."))
        self = self.with_company(self.company_id)
        self.line_ids.unlink()
        self.finding_ids.unlink()

        entries = []
        for partner, kind in self._candidates():
            entry = {"partner": partner, "kind": kind, "number": "", "errors": [], "warnings": []}
            self._entry_issues(partner, kind, entry)
            entries.append(entry)

        by_number = {}
        for entry in entries:
            if entry["number"]:
                by_number.setdefault(entry["number"], []).append(entry)
        for number, same in by_number.items():
            if len(same) > 1:
                names = ", ".join(e["partner"].display_name for e in same)
                for entry in same:
                    entry["errors"].append(self.env._(
                        "Account number %(number)s is used by several partners: %(names)s.",
                        number=number, names=names))

        states = {
            (s.partner_id.id, s.kind): s
            for s in self.env["bmd.partner.export.state"].search([("company_id", "=", self.company_id.id)])
        }
        findings = []
        lines = []
        for entry in entries:
            partner, kind = entry["partner"], entry["kind"]
            if not entry["errors"]:
                row = self._row(partner, kind, entry["number"])
                row_hash = self._hash(row)
                known = states.get((partner.id, kind))
                if self.mode == "changed" and known and known.row_hash == row_hash:
                    continue
                entry["warnings"] += self._row_warnings(partner, kind, row)
                lines.append({
                    "export_id": self.id, "partner_id": partner.id, "kind": kind,
                    "account_number": entry["number"], "row_hash": row_hash,
                    "row_json": json.dumps(row, ensure_ascii=False),
                })
            for level, key in (("error", "errors"), ("warning", "warnings")):
                findings += [
                    {"export_id": self.id, "partner_id": partner.id, "kind": kind, "level": level, "message": msg}
                    for msg in entry[key]
                ]
        self.env["bmd.partner.export.line"].create(lines)
        self.env["bmd.partner.export.finding"].create(findings)
        has_errors = any(f["level"] == "error" for f in findings)
        super(BmdPartnerExport, self).write({
            "state": "draft" if has_errors or not lines else "checked",
            "checked_on": fields.Datetime.now(),
        })
        return True

    def action_export(self):
        self.ensure_one()
        if self.state != "checked":
            raise UserError(self.env._("Run the check first. Only a checked export can be exported."))
        if self.error_count:
            raise UserError(self.env._("The check found errors. Fix them and check again."))
        if not self.line_ids:
            raise UserError(self.env._("Nothing to export: no new or changed personal accounts."))
        lines = self.line_ids.sorted(lambda l: (l.kind, int(l.account_number)))
        rows = [json.loads(line.row_json) for line in lines]
        columns = list(rows[0])
        try:
            data = write_csv(columns, rows, delimiter=self.delimiter, encoding=self.encoding)
        except UnicodeEncodeError as error:
            raise UserError(self.env._(
                "The data cannot be written with the encoding %(encoding)s: %(error)s",
                encoding=self.encoding, error=error)) from error
        if not self.include_header:
            data = data.decode(self.encoding).split("\r\n", 1)[1].encode(self.encoding)
        now = fields.Datetime.now()
        attachment = self.env["ir.attachment"].create({
            "name": "personenkonten_%s_%s.csv" % (self.company_id.id, now.strftime("%Y%m%d_%H%M%S")),
            "raw": data,
            "mimetype": "text/csv",
            "res_model": self._name,
            "res_id": self.id,
        })
        State = self.env["bmd.partner.export.state"]
        known = {(s.partner_id.id, s.kind): s for s in State.search([("company_id", "=", self.company_id.id)])}
        for line in lines:
            vals = {
                "account_number": line.account_number, "row_hash": line.row_hash,
                "exported_on": now, "export_id": self.id,
            }
            state = known.get((line.partner_id.id, line.kind))
            if state:
                state.write(vals)
            else:
                State.create(dict(vals, partner_id=line.partner_id.id, company_id=self.company_id.id, kind=line.kind))
        super(BmdPartnerExport, self).write({"state": "exported", "exported_on": now, "attachment_id": attachment.id})
        return True

    def action_download(self):
        self.ensure_one()
        if not self.attachment_id:
            raise UserError(self.env._("There is no file for this export."))
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content/%s?download=true" % self.attachment_id.id,
            "target": "self",
        }


class BmdPartnerExportLine(models.Model):
    _name = "bmd.partner.export.line"
    _description = "BMD personal account export row"
    _order = "kind, account_number"

    export_id = fields.Many2one("bmd.partner.export", required=True, ondelete="cascade", index=True)
    partner_id = fields.Many2one("res.partner", required=True, ondelete="cascade")
    kind = fields.Selection([("customer", "Customer"), ("supplier", "Supplier")], required=True)
    account_number = fields.Char(required=True)
    row_hash = fields.Char(required=True)
    row_json = fields.Text(required=True)


class BmdPartnerExportFinding(models.Model):
    _name = "bmd.partner.export.finding"
    _description = "BMD personal account export finding"
    _order = "level, id"

    export_id = fields.Many2one("bmd.partner.export", required=True, ondelete="cascade", index=True)
    partner_id = fields.Many2one("res.partner", required=True, ondelete="cascade")
    kind = fields.Selection([("customer", "Customer"), ("supplier", "Supplier")], required=True)
    level = fields.Selection([("error", "Error"), ("warning", "Warning")], required=True)
    message = fields.Char(required=True)


class BmdPartnerExportState(models.Model):
    _name = "bmd.partner.export.state"
    _description = "BMD personal account export state"
    _order = "company_id, account_number"

    partner_id = fields.Many2one("res.partner", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one("res.company", required=True, ondelete="cascade", index=True)
    kind = fields.Selection([("customer", "Customer"), ("supplier", "Supplier")], required=True)
    account_number = fields.Char(required=True)
    row_hash = fields.Char(
        required=True, help="Hash of the exported row values; a change means the partner is exported again.")
    exported_on = fields.Datetime(required=True)
    export_id = fields.Many2one("bmd.partner.export", ondelete="set null")

    _partner_company_kind_uniq = models.Constraint(
        "UNIQUE (partner_id, company_id, kind)",
        "A partner has one export state per company and kind.")
