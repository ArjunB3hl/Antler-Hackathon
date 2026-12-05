"""Attendee CSV: parsing an import file and writing a spreadsheet-safe export.

Import (`parse_import`): UTF-8 with or without a BOM, any newline style, the csv
module's quoting. The header names the columns `email`, `name`, `ticket_type` (any
order, surrounding whitespace and letter case ignored, no other column). Blank lines
are skipped and not counted; `row` in an error counts the remaining data rows from 1.
Cells are trimmed of surrounding whitespace, then checked with the registration rules
for email and name. Reasons are fixed text and never repeat a submitted value.

Export (`export_csv`): the csv module quotes commas, quotes and newlines; any cell
whose first character is `=`, `+`, `-`, `@`, tab, carriage return or line feed, or that
starts with one of those once leading whitespace and Unicode format (Cf) characters
such as a BOM are skipped, is prefixed with a single quote so Excel and Google Sheets
show it as text, never run it as a formula.
"""

from __future__ import annotations

import csv
import io
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.errors import ApiError
from app.routes.auth import _check_email, _check_name

MAX_IMPORT_BYTES = 1_048_576
MAX_IMPORT_ROWS = 1_000
IMPORT_COLUMNS = ("email", "name", "ticket_type")
EXPORT_COLUMNS = ("ticket_id", "email", "name", "ticket_type", "seat", "status", "checked_in_at")

_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r", "\n")

# The csv module refuses fields over 128 KiB by default. A file is at most 1 MiB, so a
# single over-long cell is a row error (bad name, unknown ticket type), not a broken file.
csv.field_size_limit(MAX_IMPORT_BYTES + 1)


@dataclass(frozen=True)
class ImportRow:
    number: int  # data row, counted from 1
    email: str = field(repr=False)
    name: str = field(repr=False)
    ticket_type: str = field(repr=False)


@dataclass
class ParsedImport:
    rows: list[ImportRow]  # rows that passed the column, email and name checks
    errors: list[dict]  # [{"row": n, "reason": "..."}]


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def _decode(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _invalid("The file is not valid UTF-8") from None
    if "\x00" in text:
        raise _invalid("The file contains NUL characters")
    return text


def parse_import(data: bytes) -> ParsedImport:
    """Check the file as a whole (400 / 413) and each row's own fields.

    Ticket-type names are resolved by the caller, against the event, inside its
    transaction. Raises 400 validation_error for a file that is not UTF-8, has no
    header or a wrong header, or that the csv module cannot read; 413
    payload_too_large for more than MAX_IMPORT_ROWS data rows.
    """
    text = _decode(data)
    # One lazy pass. Blank lines are skipped as they are read, and at most MAX_IMPORT_ROWS + 1
    # data rows are kept (none once the header is wrong), so a file of empty lines or of too
    # many rows never becomes a list of rows. The checks below run in the same order as
    # before on the same facts: unreadable CSV, no header, wrong header, too many rows.
    header_cells: list[str] | None = None
    header_ok = False
    data_lines: list[list[str]] = []
    data_count = 0
    try:
        for row in csv.reader(io.StringIO(text, newline="")):
            if not any(cell.strip() for cell in row):
                continue
            if header_cells is None:
                header_cells = row
                header = [cell.strip().lower() for cell in row]
                header_ok = len(header) == len(IMPORT_COLUMNS) and set(header) == set(IMPORT_COLUMNS)
                continue
            data_count += 1
            if header_ok and data_count <= MAX_IMPORT_ROWS + 1:
                data_lines.append(row)
    except csv.Error:
        raise _invalid("The file is not valid CSV") from None

    if header_cells is None:
        raise _invalid("The file has no header row")
    if not header_ok:
        raise _invalid("The header row must be exactly: email, name, ticket_type")
    if data_count > MAX_IMPORT_ROWS:
        raise ApiError(
            413, "payload_too_large", f"The file has more than {MAX_IMPORT_ROWS:,} data rows"
        )

    position = {column: header.index(column) for column in IMPORT_COLUMNS}
    rows: list[ImportRow] = []
    errors: list[dict] = []
    for number, cells in enumerate(data_lines, start=1):
        if len(cells) != len(IMPORT_COLUMNS):
            errors.append({"row": number, "reason": "wrong number of columns (expected 3)"})
            continue
        values = {column: cells[position[column]].strip() for column in IMPORT_COLUMNS}
        try:
            _check_email(values["email"])
        except ValueError as exc:
            errors.append({"row": number, "reason": f"email {exc}"})
            continue
        try:
            _check_name(values["name"])
        except ValueError as exc:
            errors.append({"row": number, "reason": f"name {exc}"})
            continue
        if not values["ticket_type"]:
            errors.append({"row": number, "reason": "ticket_type is required"})
            continue
        rows.append(ImportRow(number, values["email"], values["name"], values["ticket_type"]))
    return ParsedImport(rows, errors)


def safe_cell(value: str) -> str:
    """Neutralize a cell a spreadsheet would read as a formula."""
    if value.startswith(_FORMULA_STARTS) or _skip_padding(value).startswith(_FORMULA_STARTS):
        return "'" + value
    return value


def _skip_padding(value: str) -> str:
    """The value without leading whitespace (NBSP included) and format characters (BOM)."""
    for i, ch in enumerate(value):
        if not (ch.isspace() or unicodedata.category(ch) == "Cf"):
            return value[i:]
    return ""


def _csv_lines(rows: Iterable[Iterable[str]], *, neutralize: bool) -> str:
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    for row in rows:
        writer.writerow([safe_cell(cell) for cell in row] if neutralize else list(row))
    return out.getvalue()


def export_header_bytes() -> bytes:
    """The export's header line, UTF-8."""
    return _csv_lines([EXPORT_COLUMNS], neutralize=False).encode("utf-8")


def export_rows_bytes(rows: Iterable[Iterable[str]]) -> bytes:
    """Some export lines, UTF-8; every cell passes through `safe_cell`. Rows are written one
    by one, so batches written in order and joined are byte for byte one export_csv."""
    return _csv_lines(rows, neutralize=True).encode("utf-8")


def export_csv(rows: Iterable[Iterable[str]]) -> str:
    """Header plus one line per row; every cell passes through `safe_cell`."""
    return (export_header_bytes() + export_rows_bytes(rows)).decode("utf-8")
