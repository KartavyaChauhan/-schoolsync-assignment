from __future__ import annotations

from schoolsync.domain.models import ChangeType, ColumnSpec, ColumnType


def _col_signature(col: ColumnSpec) -> tuple:
    return (
        col.source_name,
        col.meaning,
        col.type,
        col.format if col.type == ColumnType.date else None,
        col.can_be_empty,
        col.part_of_id,
        tuple(col.empty_values),
    )


def _col_attrs_equal(a: ColumnSpec, b: ColumnSpec) -> bool:
    return _col_signature(a) == _col_signature(b)


def designs_identical(prev_columns: list[ColumnSpec] | None, curr_columns: list[ColumnSpec]) -> bool:
    """Return True if two schemas have the same column designs (ignoring confidence)."""
    if prev_columns is None:
        return False
    return [_col_signature(c) for c in prev_columns] == [_col_signature(c) for c in curr_columns]


def classify_change(
    prev_columns: list[ColumnSpec] | None,
    curr_columns: list[ColumnSpec],
) -> tuple[ChangeType | None, bool]:
    """Compare curr_columns against prev_columns.

    Returns (change_type, needs_human_review).
    change_type is None when the design is identical to prev_columns.
    """
    if prev_columns is None:
        return ChangeType.first_version, False

    if designs_identical(prev_columns, curr_columns):
        return None, False

    prev_map = {c.source_name: c for c in prev_columns}
    curr_map = {c.source_name: c for c in curr_columns}

    removed = [c for name, c in prev_map.items() if name not in curr_map]
    added = [c for name, c in curr_map.items() if name not in prev_map]
    common_names = [name for name in prev_map if name in curr_map]

    common_unchanged = all(_col_attrs_equal(prev_map[n], curr_map[n]) for n in common_names)

    if added and not removed and common_unchanged:
        change_type = ChangeType.column_added
    elif removed and not added and common_unchanged:
        change_type = ChangeType.column_removed
    elif (
        len(removed) == 1
        and len(added) == 1
        and common_unchanged
        and removed[0].meaning == added[0].meaning
        and removed[0].type == added[0].type
    ):
        change_type = ChangeType.column_renamed
    elif not added and not removed:
        widened_only = True
        for name in common_names:
            p, c = prev_map[name], curr_map[name]
            if _col_attrs_equal(p, c):
                continue
            is_widened = (
                p.type == ColumnType.integer
                and c.type == ColumnType.decimal
                and p.meaning == c.meaning
                and p.can_be_empty == c.can_be_empty
                and p.part_of_id == c.part_of_id
                and tuple(p.empty_values) == tuple(c.empty_values)
            )
            if not is_widened:
                widened_only = False
                break
        change_type = ChangeType.type_widened if widened_only else ChangeType.other
    else:
        change_type = ChangeType.other

    # Determine whether human review is required
    needs_review = False
    if change_type == ChangeType.other:
        needs_review = True

    if change_type != ChangeType.column_renamed:
        if any(not c.can_be_empty for c in removed):
            needs_review = True

    # Check if the set of ID columns changed (renaming an ID column preserves the ID).
    prev_id_names = {c.source_name for c in prev_columns if c.part_of_id}
    if change_type == ChangeType.column_renamed and removed[0].source_name in prev_id_names:
        prev_id_mapped = (prev_id_names - {removed[0].source_name}) | {added[0].source_name}
    else:
        prev_id_mapped = prev_id_names

    curr_id_names = {c.source_name for c in curr_columns if c.part_of_id}
    if prev_id_mapped != curr_id_names:
        needs_review = True

    return change_type, needs_review
