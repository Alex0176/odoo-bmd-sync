# BMD personal account (Personenkonten) import: what is documented

BMD does not publish a complete, current import specification for NTCS. This file records what could be
verified from public sources and what is an assumption. Anything marked **assumption** is configurable
in `bmd.partner.export` and must be confirmed with the tax advisor's BMD installation before the first
real import (use a test client in BMD).

## Sources

1. S. Wenninger / simplesoft.at, "Import von Buchungen und Personenkonten in BMD 5.5" (12.10.2010),
   section 2 "Import des Personenkontenstamms": https://www.simplesoft.at/BMD_Hilfe_Wiki/BMD_5_5/Import_Buchungen_und_Personenkonten.pdf
   (describes the BMD program `pr08i`; BMD 5.5, i.e. predecessor of NTCS).
2. EDV Hausleitner GmbH, "FIBU01 Schnittstelle BMD" (06.03.2019), sections 2.1.2 / 2.2.2 "Satzaufbau bei
   Personenkonten" (fixed-width record of 660 bytes written for BMD, one layout for customers and for suppliers):
   https://www.edv-hausleitner.at/fileadmin/FIBU01_SchnittstelleBMD.pdf
3. Public Odoo code: `mpi-bmd-import` (default contact mapping Kontonummer, Matchcode, Name, Strasse,
   Postleitzahl, Ort, Staat, UID-Nummer, ...) and `DanielSchenki/Odoo-BMD-Interface` (writes Konto-Nr, Name,
   Strasse, PLZ, Ort, Land, UID-Nummer, ... as a semicolon CSV; neither project documents BMD's own
   expectations, so they are no evidence for the format, only for what others tried).

## Documented (sources 1 and 2)

| Field | Evidence |
|---|---|
| Account number | numeric, 5-9 digits (source 1), 9 digits max (source 2); a number longer than 9 digits is not accepted |
| Matchcode | alphanumeric, 20 chars; "first 10 characters of the account name in capitals" (source 1, example `SCHOENBRUNN`) |
| Name | source 2: 35 chars (longer names are cut) |
| Street | source 2: 30 chars |
| Postal code | source 2: 12 chars |
| City | source 2: 20 chars |
| Country | code like `AT`, `DE`, `CH` (source 1, appendix A, column INTR) |
| VAT ID (UID) | alphanumeric, 15 chars (source 2) |
| Further fields in the fixed record | title, branch, phone (18), fax (18), e-mail (50), homepage, bank account number (20), bank code (12), SWIFT, payment term days, discount rates and days, dunning flags, collective account flag/number, credit limit, booking block; no separate IBAN field and no explicit debtor/creditor flag |
| Order of fields | for the text import the field order is defined once in `pr08i` ("Feldauswahl"); the file must follow that order |
| Header row | source 1: unlike the booking import, the personal account file has **no header row** |
| Delimiter | source 1 prefers TAB because commas and semicolons occur in company names; a delimiter is not mandated |
| Debtor/creditor | no field is documented; the type seems to follow from the account number range |

## Assumption (not documented, therefore configurable)

* File encoding: not documented. Default is UTF-8 with BOM (`utf-8-sig`); selectable per export.
* Delimiter: default `;`, selectable (TAB is the documented preference).
* Header row: the default export writes a header row (the shared CSV writer always does and it eases
  review); source 1 says `pr08i` expects none, so the option "Header row" can be switched off.
* Column names in the header are the names of source 1 / the MPI default mapping.
* Optional extra columns (phone, e-mail, website, IBAN, account kind D/K) are offered only because other
  tools send them; BMD's column names, formats and whether `pr08i` accepts them are **unverified**. IBAN in
  particular has no documented target field (only bank account number and bank code).
* Value lengths are not truncated; a **warning** is raised when a value exceeds the length of the
  fixed-width record (source 2), because it is unknown whether the variable-length import cuts or rejects.
* Matchcode is derived as documented (first 10 characters of the name, upper case).
* Which BMD client/company receives the file is chosen in BMD, not in the file.
