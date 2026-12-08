import csv
import io
import re


FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
# International phone numbers start with a plus sign and must stay readable
PHONE_NUMBER = re.compile(r"\+\d[\d ()/.-]*")


def neutralize_formula(value):
    """Prefix a text that a spreadsheet would read as a formula (CSV injection) with an apostrophe."""
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES) and not PHONE_NUMBER.fullmatch(value):
        return "'" + value
    return value


def write_csv(columns, rows, delimiter=";", encoding="utf-8-sig", line_terminator="\r\n", numeric_columns=()):
    """Return bytes of a CSV file. `columns` is a list of header names,
    `rows` an iterable of dicts keyed by those names (missing keys -> empty).

    Texts that start with a formula character are prefixed with an apostrophe, except in `numeric_columns`
    (names of columns that hold amounts, where a leading minus sign is legitimate)."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=delimiter, lineterminator=line_terminator, quoting=csv.QUOTE_MINIMAL)
    writer.writerow(columns)
    numeric = set(numeric_columns)
    for row in rows:
        writer.writerow([
            "" if row.get(c) is None else (row.get(c) if c in numeric else neutralize_formula(row.get(c)))
            for c in columns])
    return buf.getvalue().encode(encoding)


def fmt_amount(value, decimals=2, decimal_sep=","):
    return f"{value:.{decimals}f}".replace(".", decimal_sep)


def fmt_date(value, pattern="%d.%m.%Y"):
    return value.strftime(pattern) if value else ""
