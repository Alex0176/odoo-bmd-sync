import hashlib
from collections import defaultdict
from datetime import date
from fractions import Fraction

from dateutil.relativedelta import relativedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import split_every

from ..tools.bmd_csv import fmt_date, write_csv
from ..tools.constants import (
    BMD_EXTERNAL_NUMBER_MAX, BMD_RECORD_TYPE, BMD_TEXT_MAX, PERSONAL_TYPES)

NO_ACCOUNTING_LINES = ("line_section", "line_subsection", "line_note")
LINE_TERMINATOR = "\r\n"
NUMERIC_COLUMNS = ("betrag", "prozent", "steuer", "fwbetrag", "fwsteuer")
CHUNK_SIZE = 500


def _share(value, part, whole):
    """Proportional share of an integer, rounded half to even; the whole itself is returned unchanged."""
    if part == whole:
        return value
    return int(round(Fraction(value * part, whole)))


def _allocate(total, weights):
    """Split an integer over the weights; the rounding remainder goes to the largest weight (first on ties)."""
    whole = sum(weights)
    shares = [int(round(Fraction(total * weight, whole))) for weight in weights]
    rest = total - sum(shares)
    if rest:
        biggest = max(range(len(weights)), key=lambda i: (abs(weights[i]), -i))
        shares[biggest] += rest
    return shares


def _fmt_cents(cents, decimals, sep):
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    if not decimals:
        return f"{sign}{cents}"
    scale = 10 ** decimals
    return f"{sign}{cents // scale}{sep}{cents % scale:0{decimals}d}"


def _parse_cents(text, decimals, sep):
    text = (text or "").strip()
    if not text:
        return None
    sign = -1 if text.startswith("-") else 1
    whole, _sep, frac = text.lstrip("-").partition(sep)
    frac = (frac + "0" * decimals)[:decimals]
    return sign * (int(whole or 0) * 10 ** decimals + (int(frac) if frac else 0))


class _Findings:
    """Collects findings; a key suppresses repeats of the same master data problem."""

    RANK = {"error": 0, "warning": 1, "info": 2}

    def __init__(self):
        self.items = []
        self._seen = set()

    def add(self, severity, message, move=None, key=None):
        if key is not None:
            if key in self._seen:
                return
            self._seen.add(key)
        self.items.append({
            "severity": severity, "severity_rank": self.RANK[severity],
            "message": message, "move_id": move.id if move else False})

    def count(self, severity):
        return sum(1 for item in self.items if item["severity"] == severity)


class _Gross:
    """One journal item (tax lines folded in) waiting to be paired with an item of the other side."""

    def __init__(self, line, cents, tax_cents=0, fc=None, fc_decimals=0, taxes=None):
        self.line = line
        self.account = line.account_id
        self.direction = 1 if cents > 0 else -1
        self.remaining = abs(cents)
        self.tax = tax_cents * self.direction
        self.fc = None if fc is None else fc * self.direction
        self.currency = line.currency_id
        self.fc_decimals = fc_decimals
        self.taxes = taxes if taxes is not None else line.env["account.tax"]
        self.personal = self.account.account_type in PERSONAL_TYPES

    def take(self, amount):
        """Consume `amount` cents; return the (tax, foreign) parts that belong to it."""
        tax = _share(self.tax, amount, self.remaining)
        fc = None if self.fc is None else _share(self.fc, amount, self.remaining)
        self.tax -= tax
        if fc is not None:
            self.fc -= fc
        self.remaining -= amount
        return tax, fc

    @classmethod
    def merge(cls, items):
        """Net items of one account and tax code into one; None when they cancel out."""
        cents = sum(item.direction * item.remaining for item in items)
        if not cents:
            return None
        tax = sum(item.direction * item.tax for item in items)
        foreign = [None if item.fc is None else item.direction * item.fc for item in items]
        fc = None if None in foreign else sum(foreign)
        taxes = items[0].taxes
        for item in items[1:]:
            taxes |= item.taxes
        return cls(items[0].line, cents, tax, fc, items[0].fc_decimals, taxes)


class BmdExportFinding(models.Model):
    _name = "bmd.export.finding"
    _description = "BMD booking export finding"
    _order = "severity_rank, id"

    export_id = fields.Many2one("bmd.export", required=True, ondelete="cascade", index=True)
    severity = fields.Selection(
        [("error", "Error"), ("warning", "Warning"), ("info", "Note")], required=True)
    severity_rank = fields.Integer()
    move_id = fields.Many2one("account.move", string="Entry", ondelete="cascade")
    message = fields.Char(required=True)


class BmdExport(models.Model):
    _name = "bmd.export"
    _description = "BMD booking export"
    _order = "id desc"

    name = fields.Char(compute="_compute_name", store=True)
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, index=True)
    currency_id = fields.Many2one(related="company_id.currency_id")
    date_from = fields.Date(required=True, default=lambda self: self._default_period()[0])
    date_to = fields.Date(required=True, default=lambda self: self._default_period()[1])
    journal_ids = fields.Many2many(
        "account.journal", string="Journals", domain="[('company_id', '=', company_id)]",
        help="Empty: all journals.")
    state = fields.Selection(
        [("draft", "Draft"), ("checked", "Checked"), ("exported", "Exported")],
        default="draft", required=True, readonly=True, copy=False)
    finding_ids = fields.One2many("bmd.export.finding", "export_id", string="Findings", readonly=True)
    move_ids = fields.One2many("account.move", "bmd_export_id", string="Exported entries", readonly=True)
    move_count = fields.Integer(readonly=True, copy=False)
    row_count = fields.Integer(string="Rows", readonly=True, copy=False)
    duplicate_count = fields.Integer(string="Already exported entries", readonly=True, copy=False)
    zero_line_count = fields.Integer(string="Items without amount", readonly=True, copy=False)
    error_count = fields.Integer(readonly=True, copy=False)
    warning_count = fields.Integer(readonly=True, copy=False)
    odoo_debit = fields.Monetary(
        string="Odoo debit total", readonly=True, copy=False,
        help="Debit items of the selected entries, netted per account and entry (a discount line on the same "
             "account reduces the item), so the figure is comparable with the file total.")
    odoo_credit = fields.Monetary(
        string="Odoo credit total", readonly=True, copy=False,
        help="Credit items of the selected entries, netted per account and entry.")
    file_debit = fields.Monetary(string="File debit total", readonly=True, copy=False)
    file_credit = fields.Monetary(string="File credit total", readonly=True, copy=False)
    checked_checksum = fields.Char(readonly=True, copy=False)
    attachment_id = fields.Many2one("ir.attachment", string="File", readonly=True, copy=False, ondelete="set null")
    checked_on = fields.Datetime(readonly=True, copy=False)
    exported_on = fields.Datetime(readonly=True, copy=False)
    revert_log = fields.Text(readonly=True, copy=False)
    hint = fields.Char(compute="_compute_hint")

    _CONFIG_FIELDS = {"company_id", "date_from", "date_to", "journal_ids"}

    @api.model
    def _default_period(self):
        last_of_previous = fields.Date.context_today(self).replace(day=1) - relativedelta(days=1)
        return last_of_previous.replace(day=1), last_of_previous

    @api.depends("company_id", "date_from", "date_to")
    def _compute_name(self):
        for export in self:
            export.name = "%s %s - %s" % (
                export.company_id.name or "", export.date_from or "", export.date_to or "")

    @api.depends("state", "checked_on", "error_count", "row_count", "duplicate_count")
    def _compute_hint(self):
        for export in self:
            hint = False
            if export.state == "draft":
                if not export.checked_on:
                    hint = self.env._("Run the check first. Only a checked export can be exported.")
                elif export.error_count:
                    hint = self.env._(
                        "The check found %(count)s errors, so the file cannot be exported yet. Fix them (see the "
                        "findings) and run the check again.", count=export.error_count)
                elif not export.row_count:
                    hint = self.env._(
                        "Nothing to export: no posted entries in this period and these journals that are not yet "
                        "part of another export.")
            export.hint = hint

    @api.constrains("date_from", "date_to")
    def _check_dates(self):
        for export in self:
            if export.date_from > export.date_to:
                raise ValidationError(self.env._("The start date must not be after the end date."))

    def write(self, vals):
        if self._CONFIG_FIELDS & set(vals):
            if any(export.state == "exported" for export in self):
                raise UserError(self.env._("An exported booking export cannot be changed. Revert it first."))
            checked = self.filtered(lambda e: e.state == "checked")
            if checked:
                checked.finding_ids.unlink()
                vals = dict(vals, state="draft", checked_checksum=False, checked_on=False)
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_exported(self):
        if any(export.state == "exported" for export in self):
            raise UserError(self.env._("An exported booking export cannot be deleted. Revert it first."))

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def action_check(self):
        for export in self:
            if export.state == "exported":
                raise UserError(self.env._("This export is already exported."))
            result = export._build()
            export.finding_ids.unlink()
            self.env["bmd.export.finding"].create(
                [dict(item, export_id=export.id) for item in result["findings"].items])
            clean = not result["findings"].count("error") and bool(result["rows"])
            export.write({
                "state": "checked" if clean else "draft",
                "checked_checksum": result["checksum"] if clean else False,
                "checked_on": fields.Datetime.now(),
                **export._summary_values(result),
            })
        return True

    def action_export(self):
        self.ensure_one()
        if self.state != "checked":
            raise UserError(self.env._("Run the check first; only a checked export can be exported."))
        result = self._build()
        if result["findings"].count("error"):
            raise UserError(self.env._("The data now has errors. Run the check again."))
        if result["checksum"] != self.checked_checksum:
            raise UserError(self.env._(
                "The data changed since the check (the file would be different). Run the check again."))
        attachment = self.env["ir.attachment"].create({
            "name": "bmd_bookings_%s_%s_%s.csv" % (self.id, self.date_from, self.date_to),
            "raw": result["data"],
            "res_model": self._name,
            "res_id": self.id,
            "mimetype": "text/csv",
        })
        # The mark must neither flag the entries as manually modified nor post tracking messages; only sudo may write it.
        result["moves"].sudo().with_context(skip_is_manually_modified=True, tracking_disable=True).write({
            "bmd_export_id": self.id,
            "bmd_export_date": fields.Date.context_today(self),
        })
        self.write({
            "state": "exported",
            "attachment_id": attachment.id,
            "exported_on": fields.Datetime.now(),
            **self._summary_values(result),
        })
        return True

    def action_revert(self):
        self.ensure_one()
        if not self.env.user.has_group("account.group_account_manager"):
            raise AccessError(self.env._("Only accounting managers can revert a BMD export."))
        if self.state != "exported":
            raise UserError(self.env._("Only an exported booking export can be reverted."))
        marked = self.env["account.move"].sudo().search([("bmd_export_id", "=", self.id)])
        if marked != self.move_ids:
            raise UserError(self.env._(
                "%(hidden)s of the %(count)s entries of this export belong to companies you cannot access. "
                "Select all their companies in the company switcher before you revert.",
                hidden=len(marked - self.move_ids), count=len(marked)))
        moves = marked
        checksum = self.checked_checksum
        moves.with_context(skip_is_manually_modified=True, tracking_disable=True).write({
            "bmd_export_id": False, "bmd_export_date": False})
        self.attachment_id.unlink()
        entry = self.env._(
            "%(when)s %(user)s: reverted, %(count)s of %(expected)s entries released (file checksum %(checksum)s). "
            "The file is deleted; a file that was already imported into BMD is not undone there.",
            when=fields.Datetime.now(), user=self.env.user.name, count=len(moves), expected=self.move_count,
            checksum=checksum)
        self.finding_ids.unlink()
        self.write({
            "state": "draft",
            "checked_checksum": False,
            "checked_on": False,
            "exported_on": False,
            "revert_log": ((self.revert_log + "\n") if self.revert_log else "") + entry,
        })
        return True

    def action_download(self):
        self.ensure_one()
        if not self.attachment_id:
            raise UserError(self.env._("There is no file yet."))
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content/%s?download=true" % self.attachment_id.id,
            "target": "self",
        }

    def action_open_moves(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("Exported entries"),
            "res_model": "account.move",
            "view_mode": "list,form",
            "domain": [("bmd_export_id", "=", self.id)],
        }

    def _summary_values(self, result):
        return {
            "move_count": len(result["moves"]),
            "row_count": len(result["rows"]),
            "duplicate_count": result["duplicates"],
            "zero_line_count": result["zero_lines"],
            "error_count": result["findings"].count("error"),
            "warning_count": result["findings"].count("warning"),
            **result["totals"],
        }

    # ------------------------------------------------------------------
    # Building the file
    # ------------------------------------------------------------------

    def _select_moves(self):
        domain = [
            ("company_id", "=", self.company_id.id), ("state", "=", "posted"),
            ("date", ">=", self.date_from), ("date", "<=", self.date_to),
        ]
        if self.journal_ids:
            domain.append(("journal_id", "in", self.journal_ids.ids))
        moves = self.env["account.move"].with_company(self.company_id).search(domain, order="date, name, id")
        taken = moves.filtered(lambda m: m.bmd_export_id and m.bmd_export_id != self)
        return moves - taken, len(taken)

    def _build(self):
        """Compute rows, findings and the file for the current settings; writes nothing."""
        self.ensure_one()
        company = self.company_id
        env = self.env._
        decimals = company.currency_id.decimal_places
        findings = _Findings()
        moves, duplicates = self._select_moves()
        if duplicates:
            findings.add("info", env(
                "%(count)s entries are already part of another export and were left out.", count=duplicates))
        collective = {
            account_type: self.env["res.partner"]._bmd_collective_accounts(company, account_type)
            for account_type in PERSONAL_TYPES}

        rows, used_ids = [], []
        zero_lines = foreign_moves = odoo_debit = odoo_credit = 0
        odoo_net, folded, base_accounts, locked = defaultdict(int), defaultdict(int), set(), []
        for chunk_ids in split_every(CHUNK_SIZE, moves.ids):
            for move in moves.browse(chunk_ids):
                result = self._process_move(move, findings, collective, decimals)
                zero_lines += result["zero_lines"]
                if not result["ok"]:
                    continue
                used_ids.append(move.id)
                rows.extend(result["rows"])
                foreign_moves += result["foreign"]
                base_accounts |= result["base_accounts"]
                odoo_debit += result["odoo_debit"]
                odoo_credit += result["odoo_credit"]
                if self._is_locked(move):
                    locked.append((move.id, move.name or str(move.id)))
                for target, source in ((odoo_net, result["odoo_net"]), (folded, result["folded"])):
                    for account_id, cents in source.items():
                        target[account_id] += cents
            # Everything the file needs is copied into the rows; drop the cached entries to keep memory flat.
            self.env["account.move.line"].invalidate_model()
            self.env["account.move"].invalidate_model()
        if locked:
            findings.add("warning", env(
                "%(count)s entries lie in a period locked in Odoo (first: %(move)s). Check that the "
                "accountant has not booked them already.", count=len(locked), move=locked[0][1]))
        if zero_lines:
            findings.add("info", env("%(count)s items without an amount are not exported.", count=zero_lines))

        columns = company._bmd_booking_column_spec()
        keys = {key for key, _header in columns}
        if foreign_moves and not {"fwbetrag", "waehrung"} <= keys:
            findings.add("warning", env(
                "%(count)s entries are in a foreign currency but the file has no foreign amount and currency "
                "columns: only the amount in company currency is exported.", count=foreign_moves))
        self._content_findings(rows, keys, company, findings)

        formatted = [self._format_row(row, company, decimals) for row in rows]
        totals = self._controls(rows, formatted, decimals, company, findings, odoo_net, folded, base_accounts)
        scale = 10 ** decimals
        totals.update(odoo_debit=odoo_debit / scale, odoo_credit=odoo_credit / scale)
        file_rows = [{header: values.get(key, "") for key, header in columns} for values in formatted]
        data = write_csv(
            [header for _key, header in columns], file_rows,
            delimiter=company.bmd_booking_delimiter, encoding=company.bmd_booking_encoding,
            line_terminator=LINE_TERMINATOR,
            numeric_columns=[header for key, header in columns if key in NUMERIC_COLUMNS])
        return {
            "data": data, "checksum": hashlib.sha256(data).hexdigest(), "rows": rows,
            "moves": moves.browse(used_ids), "findings": findings, "duplicates": duplicates,
            "zero_lines": zero_lines, "totals": totals, "formatted": formatted,
        }

    def _content_findings(self, rows, keys, company, findings):
        """Warnings about values the file cannot carry unchanged: cut texts, ambiguous numbers, lost periods."""
        env = self.env._
        by_move = {row["meta"]["id"]: row["meta"] for row in rows}
        if "text" in keys:
            cut = [row["meta"]["name"] for row in rows if len(row["text"]) > BMD_TEXT_MAX]
            if cut:
                findings.add("warning", env(
                    "%(count)s rows have a booking text longer than %(max)s characters; it is cut (first: entry %(move)s).",
                    count=len(cut), max=BMD_TEXT_MAX, move=cut[0]))
        if "extbelegnr" in keys:
            cut = [meta["name"] for meta in by_move.values() if len(meta["ref"]) > BMD_EXTERNAL_NUMBER_MAX]
            if cut:
                findings.add("warning", env(
                    "%(count)s entries have a reference longer than %(max)s characters; it is cut in the external "
                    "document number (first: entry %(move)s).", count=len(cut), max=BMD_EXTERNAL_NUMBER_MAX, move=cut[0]))
        if "belegnr" in keys:
            numbers = defaultdict(list)
            for meta in by_move.values():
                numbers[self._document_number(meta["name"], company)].append(meta["name"])
            shared = [(number, names) for number, names in numbers.items() if len(names) > 1]
            if shared:
                findings.add("warning", env(
                    "%(count)s document numbers belong to several entries (for example %(number)s: %(moves)s). "
                    "BMD may reject them or merge the entries.",
                    count=len(shared), number=shared[0][0], moves=", ".join(shared[0][1][:3])))
            if company.bmd_belegnr_mode == "digits":
                without = [meta["name"] for meta in by_move.values() if not any(ch.isdigit() for ch in meta["name"])]
                if without:
                    findings.add("warning", env(
                        "%(count)s entry numbers contain no digits; the full number is exported "
                        "(first: entry %(move)s).", count=len(without), move=without[0]))
        if not {"buchdatum", "periode"} & keys:
            shifted = [
                meta["name"] for meta in by_move.values()
                if (meta["invoice_date"] or meta["date"]).replace(day=1) != meta["date"].replace(day=1)]
            if shifted:
                findings.add("warning", env(
                    "%(count)s entries have a document date in another month than their booking date, and the file "
                    "has neither a booking date nor a period column: BMD may derive the period from the "
                    "document date (first: entry %(move)s).", count=len(shifted), move=shifted[0]))

    def _process_move(self, move, findings, collective, decimals):
        env = self.env._
        company = move.company_id
        scale = 10 ** decimals
        label = move.name or str(move.id)
        out = {
            "ok": False, "rows": [], "zero_lines": 0, "foreign": 0,
            "odoo_net": defaultdict(int), "folded": defaultdict(int), "base_accounts": set(),
            "odoo_debit": 0, "odoo_credit": 0,
        }
        lines = move.line_ids.filtered(lambda l: l.display_type not in NO_ACCOUNTING_LINES and l.account_id)
        cents = {line.id: int(round(company.currency_id.round(line.balance) * scale)) for line in lines}
        if sum(cents.values()):
            findings.add("error", env(
                "Entry %(move)s is not balanced (debit and credit differ).", move=label), move)
            return out
        zero = lines.filtered(lambda l: not cents[l.id])
        out["zero_lines"] = len(zero)
        lines -= zero

        bad = False
        if not move.name or move.name == "/":
            bad = True
            findings.add("error", env("Entry %(move)s has no number.", move=move.id), move)
        journal = move.journal_id
        if not (journal.bmd_symbol or "").strip():
            bad = True
            findings.add("error", env(
                "Journal %(journal)s has no BMD booking symbol.", journal=journal.display_name),
                move, key=("symbol", journal.id))
        for line in lines:
            account = line.account_id
            if not account.code:
                bad = True
                findings.add("error", env(
                    "Account %(account)s has no code.", account=account.display_name), move, key=("code", account.id))
            if account.account_type in PERSONAL_TYPES:
                if not line.partner_id:
                    bad = True
                    findings.add("error", env(
                        "Entry %(move)s has a receivable/payable item without a partner.", move=label), move)
                elif account in collective[account.account_type]:
                    bad = True
                    findings.add("error", env(
                        "Entry %(move)s books partner %(partner)s on the collective account %(account)s; "
                        "a personal account is required.",
                        move=label, partner=line.partner_id.display_name, account=account.display_name), move)

        gross = self._gross_lines(move, lines, cents, findings, out)
        if bad or gross is None:
            return out
        rows = self._pair(move, gross, findings)
        if rows is None:
            return out
        per_account = defaultdict(int)
        for line in lines:
            per_account[line.account_id.id] += cents[line.id]
        for account_id, net in per_account.items():
            out["odoo_net"][account_id] += net
            out["odoo_debit"] += max(net, 0)
            out["odoo_credit"] += max(-net, 0)
        out["rows"] = rows
        out["foreign"] = 1 if any(row["fc"] is not None for row in rows) else 0
        out["ok"] = True
        return out

    def _is_locked(self, move):
        company = move.company_id
        lock = max(company.fiscalyear_lock_date or date.min, company.hard_lock_date or date.min)
        if move.journal_id.type == "sale":
            lock = max(lock, company.sale_lock_date or date.min)
        elif move.journal_id.type == "purchase":
            lock = max(lock, company.purchase_lock_date or date.min)
        return move.date <= lock

    def _gross_lines(self, move, lines, cents, findings, out):
        """Items of the entry as `_Gross`; in gross mode the tax lines are folded into their base lines.

        Returns None when the taxes of the entry cannot be exported.
        """
        company = move.company_id

        def foreign_cents(line):
            if not line.currency_id or line.currency_id == company.currency_id:
                return None
            return int(round(line.currency_id.round(line.amount_currency) * 10 ** line.currency_id.decimal_places))

        def plain(line):
            fc = foreign_cents(line)
            return _Gross(line, cents[line.id], 0, fc, line.currency_id.decimal_places if fc is not None else 0)

        if company.bmd_tax_mode == "lines":
            gross = [plain(line) for line in lines]
        else:
            gross = self._fold_taxes(move, lines, cents, findings, out, foreign_cents, plain)
        gross = self._net(gross, out)
        if company.bmd_tax_mode != "lines" and not self._check_taxes(move, gross, findings):
            return None
        gross.sort(key=lambda item: (not item.personal, item.line.id))
        return gross

    def _fold_taxes(self, move, lines, cents, findings, out, foreign_cents, plain):
        env = self.env._
        label = move.name or str(move.id)
        tax_lines = lines.filtered("tax_line_id")
        bases = lines - tax_lines
        base_taxes = {line.id: line.tax_ids.flatten_taxes_hierarchy() for line in bases}
        extra_tax, extra_fc = defaultdict(int), defaultdict(int)
        plain_tax_lines = self.env["account.move.line"]
        for tax_line in tax_lines:
            targets = bases.filtered(lambda l, t=tax_line.tax_line_id: t in base_taxes[l.id])
            weights = [cents[l.id] for l in targets]
            if not targets or not sum(weights):
                plain_tax_lines |= tax_line
                findings.add("warning", env(
                    "Tax item %(account)s of entry %(move)s has no base item and is exported as a plain row.",
                    account=tax_line.account_id.display_name, move=label), move)
                continue
            out["folded"][tax_line.account_id.id] += cents[tax_line.id]
            for target, share in zip(targets, _allocate(cents[tax_line.id], weights)):
                extra_tax[target.id] += share
            tax_fc = foreign_cents(tax_line)
            if tax_fc is None:
                continue
            if all(t.currency_id == tax_line.currency_id for t in targets):
                for target, share in zip(targets, _allocate(tax_fc, weights)):
                    extra_fc[target.id] += share
            else:
                findings.add("warning", env(
                    "The foreign currency tax amount of entry %(move)s could not be attributed.", move=label),
                    move, key=("fctax", move.id))
        gross = []
        for line in bases:
            taxes = base_taxes[line.id]
            if taxes:
                out["base_accounts"].add(line.account_id.id)
            total = cents[line.id] + extra_tax[line.id]
            if not total:
                out["zero_lines"] += 1
                continue
            fc = foreign_cents(line)
            if fc is not None:
                fc += extra_fc[line.id]
            gross.append(_Gross(
                line, total, extra_tax[line.id], fc,
                line.currency_id.decimal_places if fc is not None else 0, taxes))
        gross.extend(plain(line) for line in plain_tax_lines)
        return gross

    def _net(self, gross, out):
        """Net the items of one account and tax code: a discount line next to its invoice line must not become a row.

        An untaxed early payment discount counterpart joins the taxed items of its account.
        """
        groups = {}
        for item in gross:
            key = (item.account.id, tuple(sorted(item.taxes.ids)), item.currency.id if item.fc is not None else 0)
            groups.setdefault(key, []).append(item)
        for key in list(groups):
            if key[1] or not all(item.line.display_type == "epd" for item in groups[key]):
                continue
            targets = [k for k in groups if k[0] == key[0] and k[2] == key[2] and k[1]]
            if len(targets) == 1:
                groups[targets[0]].extend(groups.pop(key))
        netted = []
        for items in groups.values():
            item = items[0] if len(items) == 1 else _Gross.merge(items)
            if item is None:
                out["zero_lines"] += 1
            else:
                netted.append(item)
        return netted

    def _tax_code(self, item):
        """(code, percent) of a taxed item; None when it has no single code."""
        codes = {(tax.bmd_steuercode or "").strip() for tax in item.taxes}
        codes.discard("")
        if len(codes) != 1:
            return None
        code = codes.pop()
        taxes = item.taxes.filtered(lambda t: (t.bmd_steuercode or "").strip() == code)
        percent = next((abs(t.amount) for t in taxes if t.amount_type == "percent"), None)
        return code, percent

    def _check_taxes(self, move, gross, findings):
        env = self.env._
        ok = True
        for item in gross:
            missing = item.taxes.filtered(lambda t: not (t.bmd_steuercode or "").strip())
            for tax in missing:
                ok = False
                findings.add("error", env(
                    "Tax %(tax)s has no BMD tax code (used on entry %(move)s).",
                    tax=tax.display_name, move=move.name or move.id), move, key=("tax", tax.id))
            if item.taxes and not missing and not self._tax_code(item):
                ok = False
                findings.add("error", env(
                    "An item of entry %(move)s has taxes with different BMD tax codes; it cannot be exported "
                    "as one row.", move=move.name or move.id), move)
        return ok

    def _pair(self, move, gross, findings):
        """Pair debit with credit items into rows (account / counter account / amount).

        Returns None when the entry cannot be paired.
        """
        env = self.env._
        label = move.name or str(move.id)
        debit = [item for item in gross if item.direction > 0]
        credit = [item for item in gross if item.direction < 0]
        journal = move.journal_id
        meta = {
            "id": move.id, "name": move.name or "", "ref": " ".join((move.ref or "").split()),
            "invoice_date": move.invoice_date, "date": move.date,
            "symbol": (journal.bmd_symbol or "").strip(), "mappe": journal.bmd_mappe or "",
        }
        rows = []
        while debit and credit:
            d, c = debit[0], credit[0]
            amount = min(d.remaining, c.remaining)
            # The personal account leads; otherwise the item without tax, else the debit item.
            if c.personal and not d.personal or (not d.personal and not c.personal and d.taxes and not c.taxes):
                lead, other = c, d
            else:
                lead, other = d, c
            if lead.account == other.account:
                findings.add("error", env(
                    "Entry %(move)s books the account %(account)s on both sides of one row (items with different "
                    "taxes cannot be netted).", move=label, account=lead.account.display_name), move)
                return None
            if d.taxes and c.taxes and self._tax_code(d) != self._tax_code(c):
                findings.add("error", env(
                    "Entry %(move)s has taxed items on both sides; the tax code is ambiguous.", move=label), move)
                return None
            parts = {id(d): d.take(amount), id(c): c.take(amount)}
            taxed = next((x for x in (other, lead) if x.taxes), None)
            code = self._tax_code(taxed) if taxed else None
            # Debit-positive, as in Odoo: the tax of both sides counts, a tax on the credit side is negative.
            tax_signed = parts[id(d)][0] - parts[id(c)][0] if code else 0
            fc_items = [x for x in (lead, other) if parts[id(x)][1] is not None]
            if len(fc_items) == 2 and fc_items[0].currency != fc_items[1].currency:
                findings.add("warning", env(
                    "Entry %(move)s mixes foreign currencies in one row; only one is exported.", move=label),
                    move, key=("mixfc", move.id))
            fc_item = fc_items[0] if fc_items else None
            rows.append({
                "meta": meta, "lead": lead.account, "other": other.account,
                "debit": lead is d, "amount": amount,
                "code": code[0] if code else "",
                "percent": code[1] if code else None,
                "tax": abs(tax_signed) if code else None,
                "tax_signed": tax_signed,
                "fc": abs(parts[id(fc_item)][1]) if fc_item else None,
                "fc_currency": fc_item.currency if fc_item else None,
                "fc_decimals": fc_item.fc_decimals if fc_item else 0,
                "text": self._row_text(move, lead, other),
            })
            if not d.remaining:
                debit.pop(0)
            if not c.remaining:
                credit.pop(0)
        if debit or credit:
            findings.add("error", env("Entry %(move)s could not be paired into account rows.", move=label), move)
            return None
        return rows

    def _row_text(self, move, lead, other):
        for candidate in (other.line.name, lead.line.name, move.ref, move.name):
            text = " ".join((candidate or "").split())
            if text:
                return text
        return ""

    def _document_number(self, number, company):
        if company.bmd_belegnr_mode == "digits":
            groups = "".join(ch if ch.isdigit() else " " for ch in number).split()
            number = groups[-1] if groups else number
        return number

    def _format_row(self, row, company, decimals):
        meta = row["meta"]
        sep = company.bmd_booking_decimal_sep
        pattern = company.bmd_booking_date_format
        sign = 1 if row["debit"] or company.bmd_amount_mode == "bc" else -1
        percent = ""
        if row["percent"] is not None:
            percent = ("%.4f" % row["percent"]).rstrip("0").rstrip(".").replace(".", sep)
        fc = row["fc"]
        return {
            "satzart": BMD_RECORD_TYPE,
            "konto": row["lead"].code,
            "gkonto": row["other"].code,
            "belegnr": self._document_number(meta["name"], company),
            "belegdatum": fmt_date(meta["invoice_date"] or meta["date"], pattern),
            "buchdatum": fmt_date(meta["date"], pattern),
            "periode": "%02d" % meta["date"].month,
            "steuercode": row["code"],
            "buchcode": "1" if row["debit"] else "2",
            "betrag": _fmt_cents(sign * row["amount"], decimals, sep),
            "prozent": percent,
            "steuer": "" if row["tax"] is None else _fmt_cents(sign * row["tax"], decimals, sep),
            "fwbetrag": "" if fc is None else _fmt_cents(sign * fc, row["fc_decimals"], sep),
            "fwsteuer": "",
            "waehrung": row["fc_currency"].name if fc is not None else "",
            "text": row["text"][:BMD_TEXT_MAX],
            "buchsymbol": meta["symbol"],
            "mappe": meta["mappe"],
            "extbelegnr": meta["ref"][:BMD_EXTERNAL_NUMBER_MAX],
        }

    def _controls(self, rows, formatted, decimals, company, findings, odoo_net, folded, base_accounts):
        """Compare the file with Odoo account by account and tax by tax; returns the file totals.

        The amounts are read back from the formatted rows. An account without taxed items must show exactly the
        Odoo balance (minus the tax lines folded away from it); the taxed accounts absorb the rest, and the
        file as a whole must balance. The tax column must add up to the tax lines that were folded in.
        """
        env = self.env._
        sep = company.bmd_booking_decimal_sep
        file_net = defaultdict(int)
        total = tax_total = 0
        for row, values in zip(rows, formatted):
            name = row["meta"]["name"] or row["meta"]["id"]
            amount = _parse_cents(values["betrag"], decimals, sep)
            if amount is None or abs(amount) != row["amount"]:
                findings.add("error", env("Amount of entry %(move)s changed when formatted.", move=name),
                             self._move_ref(row))
                continue
            if row["tax"] is not None:
                tax = _parse_cents(values["steuer"], decimals, sep)
                if tax is None or abs(tax) != row["tax"]:
                    findings.add("error", env("Tax amount of entry %(move)s changed when formatted.", move=name),
                                 self._move_ref(row))
                    continue
            file_net[row["lead"].id] += row["amount"] if row["debit"] else -row["amount"]
            file_net[row["other"].id] += -row["amount"] if row["debit"] else row["amount"]
            total += row["amount"]
            tax_total += row["tax_signed"]
        if sum(file_net.values()):
            findings.add("error", env("The debit and credit totals of the file differ."))
        if company.bmd_tax_mode == "gross" and tax_total != sum(folded.values()):
            findings.add("error", env(
                "The tax column does not add up to the tax items of Odoo: Odoo %(odoo)s, file %(file)s.",
                odoo=_fmt_cents(sum(folded.values()), decimals, sep), file=_fmt_cents(tax_total, decimals, sep)))
        account_ids = set(file_net) | set(odoo_net) | set(folded)
        names = {account.id: account.display_name for account in self.env["account.account"].browse(account_ids)}
        for account_id in sorted(account_ids - base_accounts):
            if file_net[account_id] - odoo_net[account_id] != -folded[account_id]:
                findings.add("error", env(
                    "Control total differs on account %(account)s: Odoo %(odoo)s, file %(file)s.",
                    account=names[account_id],
                    odoo=_fmt_cents(odoo_net[account_id] - folded[account_id], decimals, sep),
                    file=_fmt_cents(file_net[account_id], decimals, sep)))
        scale = 10 ** decimals
        return {"file_debit": total / scale, "file_credit": total / scale}

    def _move_ref(self, row):
        return self.env["account.move"].browse(row["meta"]["id"])
