PERSONAL_TYPES = ("asset_receivable", "liability_payable")

# Record type of a booking row; taken from a third-party exporter (see docs/buchungen-format.md).
BMD_RECORD_TYPE = "0"
# Field lengths taken from the MPI exporter, not from a BMD specification.
BMD_TEXT_MAX = 50
BMD_EXTERNAL_NUMBER_MAX = 20

DEFAULT_COLUMNS = (
    "satzart,konto,gkonto:gKonto,belegnr,belegdatum,steuercode,buchcode,betrag,"
    "prozent,steuer,fwbetrag,fwsteuer,waehrung,text,buchsymbol")
KNOWN_COLUMNS = (
    "satzart", "konto", "gkonto", "belegnr", "belegdatum", "buchdatum", "periode", "steuercode",
    "buchcode", "betrag", "prozent", "steuer", "fwbetrag", "fwsteuer", "waehrung", "text",
    "buchsymbol", "mappe", "extbelegnr")
