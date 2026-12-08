# Odoo-bmd-Sync

Odoo 19 Community module `bmd_sync`: prepares and exports accounting data for
[BMD NTCS](https://www.bmd.com) (Austria). It maintains the personal accounts BMD needs, checks
the tax and journal mapping, and writes checked, revertible CSV files for the personal account import
and for the booking import. Maintained as open source by Biricon IT Services GmbH.

> **Important: the BMD import format is not publicly documented.** BMD publishes neither the field
> list nor the file layout of its booking and personal account import. The formats in this module
> are derived from third-party descriptions (user guides, one third-party exporter) and are therefore
> **configurable assumptions, not a specification**. Columns, delimiter, encoding, date and number
> formats can be changed per company. Verify a file with your tax advisor (ask them for the real
> import description and a test mandant) before the first productive import. The open questions are
> collected in `bmd_sync/docs/buchungen-format.md` and `bmd_sync/docs/personenkonten-format.md`.

## Disclaimer

The module is provided as is, without warranty (see the license). It does not replace the review of
your tax advisor. A file that passes the checks of this module has only been compared with Odoo, not
with BMD. Booking data goes to your accountant and the tax authorities: test with a copy of your data
and a test mandant first. The module sends nothing to BMD or any other party; it only creates files
you download.

## Why

BMD works with **personal accounts** (Personenkonten): every customer and supplier has an own account
number, and the persons must exist in BMD before any posting refers to them. Odoo's default is the
opposite: all customers share one receivable account and all suppliers one payable account.

## Features

### 1. Own account per customer and supplier (always on)

Every customer and supplier gets an account of its own. The switch *Own account for every customer and
supplier* (Company, tab *BMD*) is **on by default**; turn it off only for a company that deliberately
works with collective accounts. The account is created with the partner's name and the lowest free
number of a configurable range (customers 200001-209999, suppliers 330001-336999; the ranges must not
overlap; chart accounts inside the range are skipped; an exhausted range is an error). It is stored as
the partner's receivable/payable account. It happens in four places:

* **On install.** The `post_init_hook` gives all existing customers and suppliers of every company
  an account (stage A, see below), in portions, without sending mail. Posted items are not touched.
* **On create.** A new *commercial partner* (a company, or a person without parent) with
  `customer_rank`/`supplier_rank` > 0 gets the account of its kind in every company with the switch,
  also on multi-create and import. The same happens when a partner turns into a commercial partner
  later (parent removed, *is a company* set, rank raised by its first invoice, unarchived).
  *Demarcation:* contacts, invoice and delivery addresses below a parent get no account of their own, they
  use the one of the parent; partners that are neither customer nor supplier and archived partners
  get none either (leads and portal sign-ups would use up numbers). Creation is idempotent.
  Import with the context key `bmd_no_personal_accounts` to switch it off for one run.
* **On posting.** Every entry that goes through posting (invoices, bills, credit notes, payments,
  miscellaneous and recurring entries) moves a receivable/payable line that still sits on a collective
  account to the partner's own account.
* **On demand.** The button *Create missing personal accounts* in the company form runs the install
  step again (for example after switching the company on). It never creates a duplicate.

*Collective accounts are recognised, not guessed:* an account counts as collective if it is flagged
*Collective account*, or if it is the company default receivable/payable account.

A partner that already has posted items on a collective account keeps using it until its old items are
moved (a new entry would split the open items over two accounts). The entry stays on the collective
account and the chatter says why. Moving the old items is the job of the migration assistant.

The number assignment takes a database advisory lock, so concurrent postings and creations do not
hand out one number twice.

### 1a. Migrate to personal accounts (assistant)

*Accounting > Configuration > BMD migrate to personal accounts* (group *Accounting / Administrator*).

1. **Dry run** (*Analyse*, the default): changes nothing but the list. Per partner and account type it shows
   the collective account, the target account, the number of posted items and entries, the balance, the
   open amount, the number of reconciled items, and a blocker if there is one. *Only these partners*
   makes a pilot run possible.
2. **Stage A** creates the account of every partner without items on a collective account.
3. **Stage B** moves **all** items (posted and draft) of the other partners from the collective account to
   the new personal account. It needs the explicit confirmation, runs in batches (*Partners per batch*),
   is idempotent and resumable (run the next batch, or analyse again), and writes a chatter entry on every
   entry and partner with the old and the new account number. The move is a plain change of the
   account on the journal items (no reset to draft, no recomputation); reconciliation, balance and open
   amount are verified per partner, and the totals per account type are verified per batch, otherwise
   the batch is rolled back.

*Blockers* (the partner is skipped and the reason is named): hashed (unalterable) entries, entries in a
locked period, items reconciled with items of other partners or accounts (moving one side would break the
reconciliation), and entries that already violate Odoo's receivable/payable rule (left over from an
import). Other companies are never touched.

### 2. Personal account check

*Accounting > Configuration > BMD personal account check* lists partners with postings on collective
accounts (line count, balance, open amount, current personal account). *Detect collective accounts*
flags every account that is used by at least a configurable number of partners.

### 3. Mapping check

*Accounting > Configuration > BMD tax and journal mapping* lists, for a period, the taxes and journals
that are used in posted entries but have no *BMD tax code* or no *BMD booking symbol* (optionally a
*BMD Fibu folder*). Taxes of the same rate and use with different codes are reported as conflicts.
The codes can be entered directly in the wizard.

### 4. Personal account export

*Accounting > Configuration > BMD personal account export* writes customers and suppliers as a file for
the personal account import. Modes: *new or changed since last export* or *all*. The check reports
collective accounts, duplicate numbers, missing names, incomplete addresses, missing VAT IDs of EU
suppliers, numbers outside the configured range, texts longer than the documented field lengths, and
archived partners that still have postings. Errors block the export. The export remembers what was
exported (a hash per partner), so a later run contains only changes.

### 5. Booking export

*Accounting > Reporting > BMD booking export* writes the posted entries of a period (optionally of
selected journals) as a booking file.

* **Check first.** The check builds the file in memory and reports errors (they block the export) and
  warnings (they do not): unbalanced entries, personal items without partner or on a collective
  account, journals without symbol, taxes without code, unpairable entries, texts and references cut to
  the field length, document numbers shared by several entries, a document date in another month than
  the booking date without a period column, locked periods, foreign currency without foreign columns.
  Findings link to the entry.
* **Controls.** The formatted amounts are parsed back and compared with Odoo per account and per tax;
  the file as a whole must balance and the tax column must add up to the tax lines of Odoo.
* **Two tax modes.** *Gross* (default): one row per account pair with the gross amount and the BMD tax
  code; tax lines are folded into their base lines and discount lines are netted. *Lines*: every
  journal item is its own row.
* **Duplicate protection and revert.** Exported entries carry a mark (`bmd_export_id`,
  `bmd_export_date`) and are excluded from later exports. Only the export itself can write the mark;
  users cannot reset it through the ORM, not even accounting managers. Resetting an exported entry to
  draft logs a hint (no mail) that a re-posted entry is not exported again. Accounting managers can
  revert a whole export, which releases the entries and deletes the file; a file that was already
  imported into BMD is not undone there.
* **Deterministic.** The file is a pure function of the data. Before the export it is rebuilt and
  compared with the checksum of the check; data that changed in between blocks the export.
* **Multi-company.** Exports and findings are restricted to the allowed companies by record rules.
* **CSV hygiene.** Texts that start with `=`, `+`, `-` or `@` are prefixed with an apostrophe so a
  spreadsheet does not execute them as formulas (phone numbers such as `+43 1 234` are left alone).
* Large periods are processed in chunks to bound memory.

## Installation

1. Copy `bmd_sync` into an addons path (or add this repository to it).
2. Update the apps list and install *BMD Sync*. It depends on `account` only.
3. Give the group *Accounting / Administrator* to the users who may run checks and exports. The module
   adds no groups of its own.
4. A German translation is included (`i18n/de.po`).

## Configuration

Company, tab *BMD* (visible to accounting administrators):

| Setting | Meaning |
|---|---|
| Own account for every customer and supplier | Switch for feature 1; on by default |
| Customer / supplier accounts from - to | Number ranges for new personal accounts |
| Tax handling | `gross` or `lines` |
| Amount sign | Positive amount with a debit/credit code column, or signed amount |
| Document number | Full entry number or its last group of digits |
| Delimiter, encoding, date format, decimal separator | File format of the booking file |
| Booking file columns | Ordered list; `name:Header` renames a header. Known columns: satzart, konto, gkonto, belegnr, belegdatum, buchdatum, periode, steuercode, buchcode, betrag, prozent, steuer, fwbetrag, fwsteuer, waehrung, text, buchsymbol, mappe, extbelegnr |

Per tax: *BMD tax code*. Per journal: *BMD booking symbol* and optionally *BMD Fibu folder*. Per
account: the flag *Collective account*.

## Limits

* **The BMD import format is not publicly documented** (see above). Column order, header names, field
  lengths, tax codes and the meaning of the debit/credit code are assumptions until your advisor
  confirms them. The defaults can be wrong for your BMD version.
* There is no web-service transport. BMD documents its web service (`bmdntcsws`) only to customers; the
  exchange is file based until that description and a test mandant are available.
* Not covered: attachments, cost centres, opening balance entries (select the period so that they are
  not included), open item matching in BMD (a payment is only the booking bank / personal account).
* Not verified in a productive environment: concurrent exports and locking behaviour, setups with many
  companies, fiscal-position account mapping, cash-basis taxes, the `signed` amount mode.
* Moving old items from collective to personal accounts changes the classification of posted entries.
  The module does it only with the explicit confirmation of stage B; **let your tax advisor confirm it
  first**, and keep a backup and a trial balance from before and after (the totals per account type stay
  the same, the balances per account change). Hashed entries and locked periods are never changed.
* Not tested: parallel runs of the migration assistant by several users at once, and several companies
  with different ranges in one database.

## Tests

```
odoo-bin -d <test-db> -i bmd_sync --test-tags /bmd_sync --stop-after-init
```

The tests create their own data (prefix `ZZ`) and send no mail.

## License

LGPL-3, see `LICENSE`.
