# BMD booking import (Buchungen): what is documented, what is assumed

BMD does not publish a current import specification for NTCS bookings. This file records what could be
verified from public sources, what is only an assumption, and how the export (`bmd.export`) is built on
that. Everything marked **assumption** is configurable (company settings, tab "BMD") and must be
confirmed with the tax advisor's BMD installation, ideally by importing a small file into a test client
first. See the question list at the end.

## Sources

1. simplesoft.at, "Das Buchenprogramm in NTCS" (BMD NTCS booking program, user guide), chapters 4.5 to
   4.13 and the introduction (changes against BMD 5.5).
2. S. Wenninger / simplesoft.at, "Import von Buchungen und Personenkonten in BMD 5.5" (12.10.2010) for the
   old program `pr08i`; it describes the predecessor, not NTCS.
3. Third-party Odoo code (only evidence for what others sent, not for what BMD accepts):
   `DanielSchenki/Odoo-BMD-Interface` (semicolon CSV with the header
   `satzart;konto;gKonto;belegnr;belegdatum;steuercode;buchcode;betrag;prozent;steuer;fwbetrag;fwsteuer;waehrung;text;buchsymbol`)
   and `mpi-bmd-import` (a different layout: `belegnr;rechnungsnr;belegdat;extbelegnr;netto;brutto;bucod;steucod;gkto;personenkonto;konto;mwst;steuer;text;gegenbuchkz;verbuchkz;kost;symbol;buchdat`).
   The two layouts disagree with each other, which is why the columns are configurable. The default of
   this module follows source 3a because it carries gross amount, tax code and percent in one row.

## Documented (sources 1 and 2)

| Topic | Evidence |
|---|---|
| A booking has account (Konto), counter account (Gegenkonto), booking code BC, amount, tax code, tax percent, text | 1, chapter 4 |
| BC: debit = `1` or `S`, credit = `2`, `H` or `+` | 1, 4.10 |
| Which account is debited is normally governed by the booking symbol (AR: customer in debit, revenue in credit); BC is then pre-filled. Without a rule for the symbol the leading account (field Kto-Nr) is a debit | 1, 4.5 |
| Amount is "usually the gross booking amount", 13 integer and 2 decimal places; net entry is a switch | 1, 4.11 and 4.8 |
| Mixed tax rates: a plus sign in the percent field opens an entry per rate; the example splits 122 into 12 (20 %) and 110 (10 %) | 1, 4.8 |
| Input tax code is mandatory `2` in NTCS (was 0/empty in BMD 5.5); codes 88 and 99 no longer exist | 1, intro and 2.6 |
| NTCS creates the collective postings itself after every booking (VAT, input tax, personal collective accounts); debit/credit differences "should not be possible" | 1, intro |
| Split booking: the opening line carries neither counter account nor tax code and percent; these are entered on the following distribution lines | 1, 4.13 |
| Booking symbols: 4 letters, case insensitive; the field order of the booking line is configurable per symbol | 1, intro and 4.14 |
| A month is closed by submitting the UVA XML or exporting audit data; it can be reopened by users with the key-user right | 1, intro |
| Booking import is available (with and without cost centres); the 5.5 text import has a header row | 1/2 |

## Assumption (not documented, therefore configurable or flagged)

* Column set, order, header names, delimiter, encoding, date format, decimal separator: default is the
  layout of source 3a (company fields `bmd_booking_*`). Only `konto`, `gkonto`, `betrag` (and `buchcode`
  in amount mode "bc") are required.
* Record type `satzart` is written as `0` (value taken from source 3a, which uses `5` for attachment
  rows).
* Document number: the Odoo entry number as is; mode "digits" keeps only the last group of digits (for
  the case that NTCS wants a numeric document number). Max lengths (text 50, external number 20) come
  from the MPI exporter, not from BMD.
* One file may contain all booking symbols, the symbol is a column. Which Fibu folder (Mappe) receives the
  file is chosen at import time in BMD (`bmd_mappe` of the journal can be exported as a column).
* Whether the import recalculates the tax amount from gross, code and percent or takes the `steuer`
  column is unknown. The module writes both, consistent with each other.
* Whether credit notes are negative amounts or a flipped BC is unknown (source 1 describes BC, source 3a
  uses negative amounts with a fixed BC). Both are offered (`bmd_amount_mode`).

## Decision (a): one row per account pair with gross amount, or every Odoo item

Odoo books an invoice as receivable 120 / revenue 100 / tax 20. NTCS wants a booking
Konto / Gegenkonto / gross amount / tax code / percent and creates the tax posting itself (source 1:
automatic collective postings, gross is the standard). Exporting the tax line as well would book the tax
twice. The default is therefore `bmd_tax_mode = gross`:

* A tax line is folded into the base line(s) it belongs to (`tax_line_id` is one of the taxes in
  `tax_ids` of the base line, groups flattened). The rounded tax cents are distributed over the base
  lines proportionally to their amounts, the remainder going to the largest base. The row carries the
  gross amount, the tax code of the base line's tax, its percent, and the tax amount.
* Every row is the pairing of one debit item with one credit item (account / counter account). The
  personal account leads (Konto); otherwise the item without tax; otherwise the debit item.
* A tax without `bmd_steuercode` on an exported item is an error (taxes that are not on exported items are
  not examined). Taxes with different codes on one item, taxed items with different codes on both sides
  of a pairing, or an unpairable entry are errors, too (a negative intra-community line next to ordinary
  input-tax lines is a typical case).
* Items on the same account with the same taxes are netted before pairing, so a discount line next to its
  invoice line does not become a row of its own (+159 and -25 give one row of 134 net). An untaxed early payment
  discount counterpart joins the taxed items of its account. A group that nets to zero is counted, not exported.
* Negative percent rates (reverse charge) are exported as the absolute rate; the debit/credit code carries the
  direction.
* A tax line without base line is exported as a plain row and reported as a warning.

The alternative `bmd_tax_mode = lines` exports every item as its own row (same pairing, no tax code).
It is the fallback if NTCS wants to receive the tax postings or if the advisor prefers to post tax
codes himself. Its file totals equal the Odoo totals exactly.

## Decision (b): split bookings

An entry with several items on one side (for example one invoice with two tax rates, a bank entry with
three accounts) is exported as several rows with the **same document number**, each pairing one debit
with one credit part (greedy, in line order, personal account first). No split-booking record
(opening line without counter account, source 1, 4.13) is written, because the import format for it is
not documented. If NTCS needs the opening line, a switch can be added once the format is known.

## Sign rule

* Amount mode `bc` (default): the amount is always positive; BC `1` when the leading account (Konto) is
  debited, `2` when it is credited. A credit note therefore has the same accounts as the invoice and BC `2`.
* Amount mode `signed`: BC is written as well, and the amount is negative when BC is `2`. For tax amounts
  the same sign is used.
* Amounts are formatted from integer cents (company currency rounding), never from floats.

## Foreign currency

The booking amount is always in company currency (Odoo `balance`). For items in another currency the
foreign amount (`amount_currency`, including the allocated tax) and the ISO code are added in `fwbetrag`
and `waehrung`, with the sign rule above. If the configured columns contain neither, the check reports a
warning and only the company-currency amount is exported. `fwsteuer` is left empty (assumption: BMD
derives it); an item pair that mixes two foreign currencies exports only one and warns.

## Checks, controls, determinism

Errors block the export, warnings do not (details in the check results of the record):

| Check | Severity |
|---|---|
| Entry not balanced (sum of `balance` not 0) | error |
| Receivable/payable item without partner | error |
| Receivable/payable item on a collective account (flag `bmd_collective` or the company default) | error |
| Journal without `bmd_symbol` | error |
| Tax on an exported item without `bmd_steuercode`; ambiguous tax codes; entry cannot be paired | error |
| Account without code | error |
| Sum control (see below) | error |
| Entry in a period locked in Odoo (fiscal year, hard, sale/purchase lock) | warning |
| Text, reference or document number that the file cannot carry unchanged (cut, shared by several entries) | warning |
| Document date in another month than the booking date, and no booking date / period column | warning |
| Foreign currency without foreign columns / mixed currencies / unattributable foreign tax | warning |
| Entry already in another export (excluded, counted) | note |
| Items with amount 0 (not exported, counted) | note |

**Sum control.** In a Konto/Gegenkonto format debit and credit are equal by construction, so that check
alone proves little. The check therefore also parses the formatted amounts back, builds the net balance per
account from the rows and compares it with Odoo: accounts that carry no taxed item must match exactly
(after subtracting folded tax lines), taxed accounts absorb the difference, and the grand total must be
zero. The tax column must also add up to the folded tax lines. It compares Odoo with the file as built, not the file
with BMD. The Odoo totals shown on the export are netted per account and entry so that they are comparable with
the file totals.

The file is a pure function of the data: moves sorted by date, name, id; items in line order; no
timestamps. Before exporting, the file is rebuilt and compared with the checksum of the check, so data
changed in between blocks the export. The mark on the entries (`bmd_export_id`, `bmd_export_date`) is
written without changing the entries' tracking or `is_manually_modified`; no mail is involved.

Not covered: attachments (documents), cost centres, opening balance entries (select the period so that
they are not included), open item matching in BMD (a payment is only the booking
bank/personal account; whether BMD needs the invoice number to settle open items is unknown).

## Questions for the tax advisor

1. Which import is meant (NTCS booking import, `pr08i` successor)? Please send the field list of the import
   ("Feldauswahl"), a sample file exported from the client's NTCS and the current import description.
2. Column order and header names, delimiter, encoding, date format, decimal separator, header row yes/no.
3. Gross with tax code, or net? Does NTCS recompute the VAT posting from tax code and percent, and what
   does it do with the `steuer` column? Should Odoo's tax postings (output/input tax accounts) be omitted
   or delivered?
4. For AR/ER symbols: is the personal account the Konto or the Gegenkonto? Is BC read from the file or
   derived from the symbol? Are credit notes sent as negative amounts or with the other BC?
5. Tax code table: which BMD code for each Odoo tax (20/13/10 % domestic, input tax = 2, intra-community
   acquisition, reverse charge, exports, 0 %)? What is the code for mixed rates, is one row per rate right?
6. Split bookings: are several rows with the same document number acceptable, or is the opening line
   format required?
7. Document number: allowed length and characters (Odoo uses e.g. `INV/2026/00012`)? Document date versus
   booking date, and how the period is derived.
8. Booking symbols per journal (AR, ER, BK, KA, SO ...) and Fibu folders (Mappe) per journal.
9. Foreign currency: are foreign amount and currency expected, with which rate, or does BMD convert?
10. Payments and open items: how does BMD settle open items on personal accounts (document number
    reference)? Do bank bookings need extra fields?
11. Closed months: how does the import react to a month closed in BMD (UVA submitted)? Is a re-import of an
    already imported document number rejected or duplicated?
12. Cost centres (KORE) and document links (record type 5 in third-party code) required?
13. Opening balances and year change: should the opening entries of Odoo be exported, or does BMD
    carry the balances forward?
14. Maximum text length and handling of line breaks and semicolons in text.
