"""Generic CSV/Excel loader, delimiter detector, header finder, and value parsers."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable

from openpyxl import load_workbook

CANDIDATE_DELIMITERS = (",", ";", "\t", "|")

DAY_FIRST_FORMATS = (
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d.%m.%y",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d %b %Y",
    "%d %b %y",
    "%d/%b/%Y",
    "%d/%b/%y",
    "%d-%B-%Y",
    "%d-%B-%y",
    "%d %B %Y",
    "%d %B %y",
    "%Y-%m-%d",
    "%Y/%m/%d",
)

CURRENCY_PREFIX_RE = re.compile(r"^(?:rs\.?|inr|usd|eur|gbp|₹|\$|€|£)\s*", re.IGNORECASE)
MARKED_AMOUNT_RE = re.compile(
    r"^\s*(?:(?P<prefix>dr|cr)\.?\s+)?(?P<num>[^\s]+)(?:\s*(?P<suffix>dr|cr)\.?)?\s*$",
    re.IGNORECASE,
)


class StatementParseError(Exception):
    """Raised when a statement file cannot be read or has no detectable table."""


@dataclass(frozen=True, slots=True)
class RawStatementTable:
    """Extracted header row and candidate rows below it."""

    headers: list[str]
    rows: list[list[str]]
    header_row_index: int
    separator: str | None = None
    file_type: str = "csv"


def parse_day_first_date(raw_value: str) -> date | None:
    """Parse day-first date strings (or ISO YYYY-MM-DD) into a date object."""
    text = raw_value.strip()
    if not text:
        return None
    # Strip trailing time portion if present (e.g., "01/04/2025 10:30:00")
    date_part = text.split("T", 1)[0].strip()
    if " " in date_part and re.search(r"\d{1,2}:\d{2}", date_part):
        date_part = date_part.rsplit(" ", 1)[0].strip()

    for fmt in DAY_FIRST_FORMATS:
        try:
            return datetime.strptime(date_part, fmt).date()
        except ValueError:
            continue
    return None


def parse_plain_number(raw_value: str, *, allow_negative: bool = False) -> Decimal | None:
    """Parse standard or Indian-grouped numeric strings (e.g. '1,20,000.00')."""
    text = raw_value.strip()
    if not text:
        return None
    # Reject values containing Dr/Cr markers so amount columns are not confused with plain numbers
    if re.search(r"\b(?:dr|cr)\b", text, re.IGNORECASE):
        return None

    text = CURRENCY_PREFIX_RE.sub("", text).strip()
    is_neg = False
    if text.startswith("(") and text.endswith(")"):
        is_neg = True
        text = text[1:-1].strip()
    elif text.startswith("-"):
        is_neg = True
        text = text[1:].strip()
    elif text.startswith("+"):
        text = text[1:].strip()

    cleaned = text.replace(",", "").replace(" ", "")
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None

    if not val.is_finite():
        return None
    if is_neg:
        val = -val
    if not allow_negative and val < 0:
        return None
    return val.quantize(Decimal("0.01"))


def parse_marked_amount(raw_value: str) -> tuple[Decimal, str] | None:
    """Parse a single amount cell marked with Dr (out) or Cr (in)."""
    text = raw_value.strip()
    if not text:
        return None
    text = CURRENCY_PREFIX_RE.sub("", text).strip()
    match = MARKED_AMOUNT_RE.match(text)
    if not match:
        return None

    marker = match.group("prefix") or match.group("suffix")
    if not marker:
        return None
    direction = marker.lower()
    if direction not in ("dr", "cr"):
        return None

    num_str = match.group("num").replace(",", "").strip()
    try:
        val = Decimal(num_str)
    except InvalidOperation:
        return None
    if not val.is_finite() or val < 0:
        return None
    return val.quantize(Decimal("0.01")), direction


def _decode_csv_bytes(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise StatementParseError("Unable to decode CSV text as UTF-8 or Latin-1.")


def detect_csv_delimiter(text: str) -> str:
    """Detect the CSV separator across candidate delimiters without relying on column names."""
    sample_lines = [line for line in text.splitlines()[:60] if line.strip()]
    if not sample_lines:
        return ","

    best_delim = ","
    best_score = (-1, -1)

    for delim in CANDIDATE_DELIMITERS:
        rows = list(csv.reader(sample_lines, delimiter=delim))
        widths = [len([c for c in r if c.strip()]) for r in rows]
        wide_counts = [w for w in widths if w >= 3]
        if not wide_counts:
            continue
        # Score by number of rows with consistent wide column count
        freq: dict[int, int] = {}
        for w in wide_counts:
            freq[w] = freq.get(w, 0) + 1
        dominant_width, dominant_rows = max(freq.items(), key=lambda kv: (kv[1], kv[0]))
        score = (dominant_rows, dominant_width)
        if score > best_score:
            best_score = score
            best_delim = delim

    return best_delim


def _stringify_excel_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # Round IEEE-754 float noise (e.g. 85725.25999999999 -> 85725.26)
        rounded = round(value, 6)
        if rounded.is_integer():
            return str(int(rounded))
        return f"{rounded:.6f}".rstrip("0").rstrip(".")
    return str(value)


def _load_raw_grid_from_bytes(raw_bytes: bytes, filename: str) -> tuple[list[list[str]], str, str | None]:
    suffix = Path(filename).suffix.lower()
    if suffix in (".xlsx", ".xlsm", ".xltx", ".xltm"):
        try:
            wb = load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
        except Exception as exc:
            raise StatementParseError(f"Could not open Excel file '{filename}': {exc}") from exc
        try:
            chosen_rows: list[list[str]] = []
            for sheet in wb.worksheets:
                rows = [
                    [_stringify_excel_cell(cell) for cell in row]
                    for row in sheet.iter_rows(values_only=True)
                ]
                # Trim trailing completely empty columns per row
                trimmed = []
                for r in rows:
                    while r and not r[-1].strip():
                        r.pop()
                    trimmed.append(r)
                if sum(1 for r in trimmed if any(c.strip() for c in r)) > sum(
                    1 for r in chosen_rows if any(c.strip() for c in r)
                ):
                    chosen_rows = trimmed
            if not chosen_rows:
                raise StatementParseError(f"Excel file '{filename}' contains no data.")
            return chosen_rows, "excel", None
        finally:
            wb.close()

    if suffix == ".xls":
        raise StatementParseError(
            "Legacy .xls binary format is not supported; please save as .xlsx or .csv."
        )

    text = _decode_csv_bytes(raw_bytes)
    delim = detect_csv_delimiter(text)
    rows = [list(row) for row in csv.reader(io.StringIO(text, newline=""), delimiter=delim)]
    if not rows:
        raise StatementParseError(f"CSV file '{filename}' is empty.")
    return rows, "csv", delim


def _row_has_date_and_number(row: Iterable[str]) -> bool:
    has_date = False
    has_num = False
    for cell in row:
        txt = cell.strip()
        if not txt:
            continue
        if not has_date and parse_day_first_date(txt) is not None:
            has_date = True
        elif not has_num and (
            parse_plain_number(txt, allow_negative=True) is not None
            or parse_marked_amount(txt) is not None
        ):
            has_num = True
        if has_date and has_num:
            return True
    return False


def _looks_like_header_row(row: list[str]) -> bool:
    non_empty = [c.strip() for c in row if c.strip()]
    if len(non_empty) < 3:
        return False
    # Header labels must be distinct text strings, not dates or numbers
    if len(set(non_empty)) != len(non_empty):
        return False
    numeric_or_date = sum(
        1
        for cell in non_empty
        if parse_day_first_date(cell) is not None
        or parse_plain_number(cell, allow_negative=True) is not None
        or parse_marked_amount(cell) is not None
    )
    return numeric_or_date == 0


def extract_statement_table(raw_bytes: bytes, filename: str) -> RawStatementTable:
    """Locate the table header row and extract rows below it from CSV or Excel."""
    grid, file_type, delim = _load_raw_grid_from_bytes(raw_bytes, filename)

    best_idx: int | None = None
    best_score = -1

    max_scan = min(len(grid), 80)
    for idx in range(max_scan):
        row = grid[idx]
        if not _looks_like_header_row(row):
            continue
        header_width = len(row)
        non_empty_headers = len([c for c in row if c.strip()])
        support = 0
        for follower in grid[idx + 1 : idx + 25]:
            non_empty_cells = len([c for c in follower if c.strip()])
            if non_empty_cells < 3:
                continue
            if len(follower) <= header_width + 1 and _row_has_date_and_number(follower):
                support += 1
        if support == 0:
            continue
        score = support * 10 + non_empty_headers
        if score > best_score:
            best_score = score
            best_idx = idx

    if best_idx is None:
        raise StatementParseError(
            f"Could not find a valid statement table header in '{filename}'."
        )

    raw_header = grid[best_idx]
    # Trim trailing blank header cells only
    while raw_header and not raw_header[-1].strip():
        raw_header.pop()

    width = len(raw_header)
    data_rows: list[list[str]] = []
    for row in grid[best_idx + 1 :]:
        if not any(c.strip() for c in row):
            continue
        padded = list(row[:width]) + [""] * max(0, width - len(row))
        data_rows.append(padded)

    if not data_rows:
        raise StatementParseError(f"No rows found beneath header in '{filename}'.")

    return RawStatementTable(
        headers=raw_header,
        rows=data_rows,
        header_row_index=best_idx,
        separator=delim,
        file_type=file_type,
    )


def excel_serial_to_date(serial_str: str) -> date | None:
    """Convert numeric Excel serial date (1900 date system) if in realistic range."""
    try:
        serial = float(serial_str)
    except ValueError:
        return None
    if not (20000 <= serial <= 80000):
        return None
    return (datetime(1899, 12, 30) + timedelta(days=int(serial))).date()
