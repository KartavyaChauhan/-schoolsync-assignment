from __future__ import annotations

from schoolsync.domain.checks import (
    all_data_checks_passed,
    decide_suggestion,
    evaluate_suggestion,
)
from schoolsync.domain.models import CheckName, ColumnSpec, ColumnType, Decision, Meaning


def _col(source_name: str, meaning: Meaning, col_type: ColumnType = ColumnType.text, **kw) -> ColumnSpec:
    return ColumnSpec(
        source_name=source_name,
        meaning=meaning,
        type=col_type,
        can_be_empty=kw.get("can_be_empty", False),
        part_of_id=kw.get("part_of_id", False),
        format=kw.get("format"),
        empty_values=kw.get("empty_values", []),
    )


def test_column_missing_causes_rejected():
    cols = [_col("Roll", Meaning.student_id, part_of_id=True), _col("Ghost", Meaning.other)]
    rows = [("a.csv", 1, {"Roll": "001"})]
    checks = evaluate_suggestion(cols, rows)
    assert decide_suggestion(checks, False) == Decision.rejected
    ghost = next(c for c in checks if c.check == CheckName.column_exists and c.column == "Ghost")
    assert ghost.passed is False and ghost.checked == 1 and ghost.failed == 1


def test_type_cast_threshold_boundary():
    cols = [_col("Id", Meaning.student_id, part_of_id=True), _col("Marks", Meaning.marks, ColumnType.integer, can_be_empty=True)]
    rows = [("a.csv", i, {"Id": str(i), "Marks": "bad" if i == 1 else "50"}) for i in range(1, 1001)]
    checks = evaluate_suggestion(cols, rows)
    cast_chk = next(c for c in checks if c.check == CheckName.type_cast)
    assert cast_chk.checked == 1000 and cast_chk.failed == 1 and cast_chk.passed is True
    assert decide_suggestion(checks, False) == Decision.approved

    # 2 failures out of 1000 -> 0.002 > 0.001 -> fails
    rows_fail = [("a.csv", i, {"Id": str(i), "Marks": "bad" if i <= 2 else "50"}) for i in range(1, 1001)]
    checks_fail = evaluate_suggestion(cols, rows_fail)
    cast_fail = next(c for c in checks_fail if c.check == CheckName.type_cast)
    assert cast_fail.passed is False and cast_fail.failed == 2
    assert decide_suggestion(checks_fail, False) == Decision.needs_review


def test_id_checks_and_all_data_checks_passed():
    cols = [_col("Roll", Meaning.student_id, ColumnType.integer, part_of_id=True)]
    rows = [
        ("a.csv", 1, {"Roll": "001"}),
        ("a.csv", 2, {"Roll": "002"}),
        ("a.csv", 3, {"Roll": " 001 "}),
        ("a.csv", 4, {"Roll": ""}),
    ]
    checks = evaluate_suggestion(cols, rows)
    lz = next(c for c in checks if c.check == CheckName.leading_zeros)
    assert lz.passed is False and lz.failed == 3
    id_ne = next(c for c in checks if c.check == CheckName.id_not_empty)
    assert id_ne.passed is False and id_ne.failed == 1 and id_ne.sample_rows[0].source_row == 4
    id_uq = next(c for c in checks if c.check == CheckName.id_unique)
    assert id_uq.passed is False and id_uq.checked == 3 and id_uq.failed == 1 and id_uq.sample_rows[0].source_row == 3
    assert all_data_checks_passed(checks) is False


def test_no_id_present_skips_id_not_empty_and_id_unique():
    cols = [_col("Name", Meaning.student_name)]
    rows = [("a.csv", 1, {"Name": "Alice"})]
    checks = evaluate_suggestion(cols, rows)
    names = [c.check for c in checks]
    assert CheckName.id_present in names
    assert CheckName.id_not_empty not in names
    assert CheckName.id_unique not in names
    assert decide_suggestion(checks, False) == Decision.needs_review


def test_date_ambiguous_fails_only_when_all_valid_dates_are_ambiguous():
    cols = [
        _col("Id", Meaning.student_id, part_of_id=True),
        _col("D", Meaning.date, ColumnType.date, format="DD/MM/YYYY"),
    ]
    amb_rows = [("a.csv", 1, {"Id": "1", "D": "06/07/2026"}), ("a.csv", 2, {"Id": "2", "D": "12/01/2026"})]
    checks1 = evaluate_suggestion(cols, amb_rows)
    amb1 = next(c for c in checks1 if c.check == CheckName.date_ambiguous)
    assert amb1.passed is False and amb1.checked == 2 and amb1.failed == 2

    mixed_rows = amb_rows + [("a.csv", 3, {"Id": "3", "D": "15/06/2026"})]
    checks2 = evaluate_suggestion(cols, mixed_rows)
    amb2 = next(c for c in checks2 if c.check == CheckName.date_ambiguous)
    assert amb2.passed is True and amb2.checked == 3 and amb2.failed == 2
