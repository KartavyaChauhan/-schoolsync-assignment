from __future__ import annotations

from schoolsync.domain.models import ChangeType, ColumnSpec, ColumnType, Meaning
from schoolsync.domain.versioning import classify_change


def _col(source_name: str, meaning: Meaning, col_type: ColumnType = ColumnType.text, **kw) -> ColumnSpec:
    return ColumnSpec(
        source_name=source_name,
        meaning=meaning,
        type=col_type,
        can_be_empty=kw.get("can_be_empty", False),
        part_of_id=kw.get("part_of_id", False),
        format=kw.get("format"),
        empty_values=kw.get("empty_values", []),
        confidence=kw.get("confidence", 0.9),
    )


def test_first_version_and_identical_design():
    cols = [_col("Roll", Meaning.student_id, part_of_id=True)]
    assert classify_change(None, cols) == (ChangeType.first_version, False)

    # Confidence difference alone does NOT create a new version
    cols_diff_conf = [_col("Roll", Meaning.student_id, part_of_id=True, confidence=0.5)]
    assert classify_change(cols, cols_diff_conf) == (None, False)


def test_column_added_and_removed():
    v1 = [_col("Roll", Meaning.student_id, part_of_id=True), _col("DOB", Meaning.date_of_birth, ColumnType.date, format="DD/MM/YYYY")]
    v2 = v1 + [_col("House", Meaning.house, can_be_empty=True)]
    assert classify_change(v1, v2) == (ChangeType.column_added, False)

    # Removing a required column (can_be_empty=False) needs human review
    v3 = [_col("Roll", Meaning.student_id, part_of_id=True)]
    assert classify_change(v1, v3) == (ChangeType.column_removed, True)

    # Removing an optional column does NOT need review
    assert classify_change(v2, v1) == (ChangeType.column_removed, False)


def test_column_renamed_including_id_column():
    v1 = [_col("Roll_No", Meaning.student_id, part_of_id=True), _col("Marks", Meaning.marks, ColumnType.integer)]
    v2 = [_col("Admission_No", Meaning.student_id, part_of_id=True), _col("Marks", Meaning.marks, ColumnType.integer)]
    assert classify_change(v1, v2) == (ChangeType.column_renamed, False)


def test_type_widened_and_other():
    v1 = [_col("Roll", Meaning.student_id, part_of_id=True), _col("Marks", Meaning.marks, ColumnType.integer)]
    v2 = [_col("Roll", Meaning.student_id, part_of_id=True), _col("Marks", Meaning.marks, ColumnType.decimal)]
    assert classify_change(v1, v2) == (ChangeType.type_widened, False)

    # Narrowing decimal -> integer is "other" and requires review
    assert classify_change(v2, v1) == (ChangeType.other, True)

    # Changing ID columns triggers review
    v3 = [_col("Roll", Meaning.student_id, part_of_id=True), _col("Marks", Meaning.marks, ColumnType.integer, part_of_id=True)]
    assert classify_change(v1, v3) == (ChangeType.other, True)
