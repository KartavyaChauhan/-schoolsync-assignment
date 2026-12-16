from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from schoolsync.domain.models import ColumnType

_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_DEC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_LEADING_ZERO_RE = re.compile(r"^[+-]?0[0-9]")

_SLASH_OR_DASH_DATE_RE = re.compile(r"^(\d{2})([/-])(\d{2})\2(\d{4})$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_MON_DATE_RE = re.compile(r"^(\d{2})-([A-Za-z]{3})-(\d{4})$")

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_BOOL_TRUE = frozenset({"y", "yes", "true", "t", "1"})
_BOOL_FALSE = frozenset({"n", "no", "false", "f", "0"})


def trim_raw_value(raw: Any) -> str | None:
    """Return trimmed string representation, or None if missing/null."""
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, bool):
        return "true" if raw else "false"
    return str(raw).strip()


def is_empty_value(trimmed: str | None, empty_values: frozenset[str]) -> bool:
    """Return True if value is missing, whitespace-only, or in empty_values."""
    if trimmed is None or trimmed == "":
        return True
    return trimmed in empty_values


def has_leading_zero(trimmed: str) -> bool:
    """Return True for numeric strings like '000123' or '07.5' (not '0' or '0.5')."""
    return bool(_LEADING_ZERO_RE.match(trimmed))


def parse_date_strict(trimmed: str, fmt: str) -> date | None:
    """Parse a trimmed string according to one of the 6 allowed SchoolSync date formats."""
    if fmt == "YYYY-MM-DD":
        m = _ISO_DATE_RE.match(trimmed)
        if not m:
            return None
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    elif fmt == "DD-Mon-YYYY":
        m = _MON_DATE_RE.match(trimmed)
        if not m:
            return None
        day = int(m.group(1))
        month = _MONTHS.get(m.group(2).lower(), 0)
        year = int(m.group(3))
        if month == 0:
            return None
    elif fmt in ("DD/MM/YYYY", "MM/DD/YYYY"):
        m = _SLASH_OR_DASH_DATE_RE.match(trimmed)
        if not m or m.group(2) != "/":
            return None
        p1, p2, year = int(m.group(1)), int(m.group(3)), int(m.group(4))
        day, month = (p1, p2) if fmt == "DD/MM/YYYY" else (p2, p1)
    elif fmt in ("DD-MM-YYYY", "MM-DD-YYYY"):
        m = _SLASH_OR_DASH_DATE_RE.match(trimmed)
        if not m or m.group(2) != "-":
            return None
        p1, p2, year = int(m.group(1)), int(m.group(3)), int(m.group(4))
        day, month = (p1, p2) if fmt == "DD-MM-YYYY" else (p2, p1)
    else:
        return None

    if year < 1 or year > 9999:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def is_date_ambiguous(trimmed: str, fmt: str) -> bool:
    """Return True if a valid DD/MM or MM/DD date is also valid with day and month swapped."""
    if fmt == "DD/MM/YYYY":
        swapped = "MM/DD/YYYY"
    elif fmt == "MM/DD/YYYY":
        swapped = "DD/MM/YYYY"
    elif fmt == "DD-MM-YYYY":
        swapped = "MM-DD-YYYY"
    elif fmt == "MM-DD-YYYY":
        swapped = "DD-MM-YYYY"
    else:
        return False
    return parse_date_strict(trimmed, swapped) is not None


def cast_value(
    trimmed: str, col_type: ColumnType, date_format: str | None = None
) -> tuple[bool, Any]:
    """Cast a non-empty trimmed string to the target column type."""
    if col_type == ColumnType.text:
        return True, trimmed

    if col_type == ColumnType.integer:
        if not _INT_RE.match(trimmed):
            return False, None
        return True, int(trimmed)

    if col_type == ColumnType.decimal:
        if not _DEC_RE.match(trimmed):
            return False, None
        try:
            return True, Decimal(trimmed)
        except InvalidOperation:
            return False, None

    if col_type == ColumnType.boolean:
        low = trimmed.lower()
        if low in _BOOL_TRUE:
            return True, True
        if low in _BOOL_FALSE:
            return True, False
        return False, None

    if col_type == ColumnType.date:
        if not date_format:
            return False, None
        parsed = parse_date_strict(trimmed, date_format)
        if parsed is None:
            return False, None
        return True, parsed

    return False, None
