from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from schoolsync.domain.casting import (
    cast_value,
    has_leading_zero,
    is_date_ambiguous,
    is_empty_value,
    trim_raw_value,
)
from schoolsync.domain.models import ColumnType


def test_trim_and_empty_values():
    assert trim_raw_value(None) is None
    assert trim_raw_value("  hello  ") == "hello"
    empty_set = frozenset({"AB", "N/A"})
    assert is_empty_value(None, empty_set) is True
    assert is_empty_value("", empty_set) is True
    assert is_empty_value("AB", empty_set) is True
    assert is_empty_value("ab", empty_set) is False
    assert is_empty_value("0", empty_set) is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0078", 78),
        ("-12", -12),
        ("+5", 5),
        ("0", 0),
    ],
)
def test_cast_integer_valid(raw, expected):
    ok, val = cast_value(raw, ColumnType.integer)
    assert ok is True and val == expected


@pytest.mark.parametrize("raw", ["78.5", "1,000", "AB", "12a", ""])
def test_cast_integer_invalid(raw):
    ok, _ = cast_value(raw, ColumnType.integer)
    assert ok is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("78.5", Decimal("78.5")),
        (".5", Decimal("0.5")),
        ("100", Decimal("100")),
        ("-0.25", Decimal("-0.25")),
    ],
)
def test_cast_decimal_valid(raw, expected):
    ok, val = cast_value(raw, ColumnType.decimal)
    assert ok is True and val == expected


@pytest.mark.parametrize("raw", ["1,000.5", "NaN", "Infinity", "abc", "."])
def test_cast_decimal_invalid(raw):
    ok, _ = cast_value(raw, ColumnType.decimal)
    assert ok is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("y", True),
        ("YES", True),
        ("True", True),
        ("t", True),
        ("1", True),
        ("n", False),
        ("No", False),
        ("FALSE", False),
        ("f", False),
        ("0", False),
    ],
)
def test_cast_boolean_valid(raw, expected):
    ok, val = cast_value(raw, ColumnType.boolean)
    assert ok is True and val is expected


def test_cast_boolean_invalid():
    assert cast_value("maybe", ColumnType.boolean) == (False, None)
    assert cast_value("2", ColumnType.boolean) == (False, None)


def test_cast_date_formats_and_calendar_validation():
    assert cast_value("15/06/2026", ColumnType.date, "DD/MM/YYYY") == (True, date(2026, 6, 15))
    assert cast_value("06/15/2026", ColumnType.date, "MM/DD/YYYY") == (True, date(2026, 6, 15))
    assert cast_value("15-06-2026", ColumnType.date, "DD-MM-YYYY") == (True, date(2026, 6, 15))
    assert cast_value("06-15-2026", ColumnType.date, "MM-DD-YYYY") == (True, date(2026, 6, 15))
    assert cast_value("2026-06-15", ColumnType.date, "YYYY-MM-DD") == (True, date(2026, 6, 15))
    assert cast_value("05-Jul-2026", ColumnType.date, "DD-Mon-YYYY") == (True, date(2026, 7, 5))

    # Invalid calendar dates and format mismatches
    assert cast_value("31/02/2026", ColumnType.date, "DD/MM/YYYY")[0] is False
    assert cast_value("29/02/2024", ColumnType.date, "DD/MM/YYYY") == (True, date(2024, 2, 29))
    assert cast_value("29/02/2025", ColumnType.date, "DD/MM/YYYY")[0] is False
    assert cast_value("5/06/2026", ColumnType.date, "DD/MM/YYYY")[0] is False
    assert cast_value("15-06-2026", ColumnType.date, "DD/MM/YYYY")[0] is False


def test_leading_zero_detection():
    assert has_leading_zero("000123") is True
    assert has_leading_zero("07.5") is True
    assert has_leading_zero("-05") is True
    assert has_leading_zero("0") is False
    assert has_leading_zero("0.5") is False
    assert has_leading_zero("123") is False


def test_date_ambiguity():
    assert is_date_ambiguous("06/07/2026", "DD/MM/YYYY") is True
    assert is_date_ambiguous("15/06/2026", "DD/MM/YYYY") is False
    assert is_date_ambiguous("12-12-2026", "DD-MM-YYYY") is True
    assert is_date_ambiguous("2026-06-07", "YYYY-MM-DD") is False
