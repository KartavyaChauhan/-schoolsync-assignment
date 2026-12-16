from __future__ import annotations

from typing import Any, Sequence

from schoolsync.domain.casting import (
    cast_value,
    has_leading_zero,
    is_date_ambiguous,
    is_empty_value,
    trim_raw_value,
)
from schoolsync.domain.models import (
    AMBIGUOUS_DATE_FORMATS,
    DATA_CHECK_NAMES,
    CheckName,
    CheckResult,
    ColumnSpec,
    ColumnType,
    Decision,
    RowRef,
)

MAX_SAMPLE_ROWS = 10
TYPE_CAST_MAX_FAILURE_RATE = 0.001

RawRowTuple = tuple[str, int, dict[str, Any]]


def _make_check(
    check: CheckName,
    column: str | None,
    passed: bool,
    checked: int,
    failed: int,
    sample_rows: list[RowRef],
) -> CheckResult:
    failure_rate = (failed / checked) if checked > 0 else 0.0
    return CheckResult(
        check=check,
        column=column,
        passed=passed,
        checked=checked,
        failed=failed,
        failure_rate=failure_rate,
        sample_rows=sample_rows,
    )


def evaluate_suggestion(
    columns: list[ColumnSpec],
    raw_rows: Sequence[RawRowTuple],
) -> list[CheckResult]:
    """Run all column and table checks against raw rows ordered by (source_file, source_row).

    raw_rows MUST already be ordered by (source_file, source_row) ascending so sample_rows
    and id_unique tie-breaking follow the contract deterministically.
    """
    total_rows = len(raw_rows)
    n_cols = len(columns)

    exists_flags = [False] * n_cols
    empty_sets = [frozenset(c.empty_values) for c in columns]

    cast_checked = [0] * n_cols
    cast_failed = [0] * n_cols
    cast_samples: list[list[RowRef]] = [[] for _ in range(n_cols)]

    lz_checked = [0] * n_cols
    lz_failed = [0] * n_cols
    lz_samples: list[list[RowRef]] = [[] for _ in range(n_cols)]

    amb_checked = [0] * n_cols
    amb_failed = [0] * n_cols
    amb_samples: list[list[RowRef]] = [[] for _ in range(n_cols)]

    ne_failed = [0] * n_cols
    ne_samples: list[list[RowRef]] = [[] for _ in range(n_cols)]

    id_indices = [idx for idx, c in enumerate(columns) if c.part_of_id]
    has_id = len(id_indices) > 0
    id_not_empty_failed = 0
    id_not_empty_samples: list[RowRef] = []
    id_unique_checked = 0
    id_unique_failed = 0
    id_unique_samples: list[RowRef] = []
    seen_ids: set[tuple[str, ...]] = set()

    # Precompute column metadata flags to avoid attribute lookups in the hot loop.
    col_meta = [
        (
            c.source_name,
            c.type,
            c.format,
            c.can_be_empty,
            c.type != ColumnType.text,
            c.type in (ColumnType.integer, ColumnType.decimal),
            c.type == ColumnType.date and c.format in AMBIGUOUS_DATE_FORMATS,
        )
        for c in columns
    ]

    for source_file, source_row, row_data in raw_rows:
        id_parts: list[str] | None = [] if has_id else None
        id_has_empty = False

        for idx in range(n_cols):
            src_name, col_type, col_fmt, can_be_empty, do_cast, do_lz, do_amb = col_meta[idx]
            if src_name in row_data:
                exists_flags[idx] = True
                raw_val = row_data[src_name]
            else:
                raw_val = None

            trimmed = trim_raw_value(raw_val)
            empty = is_empty_value(trimmed, empty_sets[idx])

            if empty:
                if not can_be_empty:
                    ne_failed[idx] += 1
                    if len(ne_samples[idx]) < MAX_SAMPLE_ROWS:
                        ne_samples[idx].append(RowRef(source_file=source_file, source_row=source_row))
                if columns[idx].part_of_id:
                    id_has_empty = True
                continue

            # Non-empty value
            assert trimmed is not None
            if columns[idx].part_of_id and id_parts is not None and not id_has_empty:
                id_parts.append(trimmed)

            if do_cast:
                cast_checked[idx] += 1
                ok, _ = cast_value(trimmed, col_type, col_fmt)
                if not ok:
                    cast_failed[idx] += 1
                    if len(cast_samples[idx]) < MAX_SAMPLE_ROWS:
                        cast_samples[idx].append(RowRef(source_file=source_file, source_row=source_row))
                elif do_amb and col_fmt is not None:
                    amb_checked[idx] += 1
                    if is_date_ambiguous(trimmed, col_fmt):
                        amb_failed[idx] += 1
                        if len(amb_samples[idx]) < MAX_SAMPLE_ROWS:
                            amb_samples[idx].append(RowRef(source_file=source_file, source_row=source_row))

            if do_lz:
                lz_checked[idx] += 1
                if has_leading_zero(trimmed):
                    lz_failed[idx] += 1
                    if len(lz_samples[idx]) < MAX_SAMPLE_ROWS:
                        lz_samples[idx].append(RowRef(source_file=source_file, source_row=source_row))

        if has_id:
            if id_has_empty:
                id_not_empty_failed += 1
                if len(id_not_empty_samples) < MAX_SAMPLE_ROWS:
                    id_not_empty_samples.append(RowRef(source_file=source_file, source_row=source_row))
            else:
                id_unique_checked += 1
                key = tuple(id_parts)  # type: ignore[arg-type]
                if key in seen_ids:
                    id_unique_failed += 1
                    if len(id_unique_samples) < MAX_SAMPLE_ROWS:
                        id_unique_samples.append(RowRef(source_file=source_file, source_row=source_row))
                else:
                    seen_ids.add(key)

    results: list[CheckResult] = []
    for idx, c in enumerate(columns):
        exists_ok = exists_flags[idx]
        results.append(
            _make_check(
                CheckName.column_exists,
                c.source_name,
                exists_ok,
                1,
                0 if exists_ok else 1,
                [],
            )
        )
        if c.type != ColumnType.text:
            ch = cast_checked[idx]
            fa = cast_failed[idx]
            rate = (fa / ch) if ch > 0 else 0.0
            results.append(
                _make_check(
                    CheckName.type_cast,
                    c.source_name,
                    rate <= TYPE_CAST_MAX_FAILURE_RATE,
                    ch,
                    fa,
                    cast_samples[idx],
                )
            )
        if c.type in (ColumnType.integer, ColumnType.decimal):
            ch = lz_checked[idx]
            fa = lz_failed[idx]
            results.append(
                _make_check(
                    CheckName.leading_zeros,
                    c.source_name,
                    fa == 0,
                    ch,
                    fa,
                    lz_samples[idx],
                )
            )
        if c.type == ColumnType.date and c.format in AMBIGUOUS_DATE_FORMATS:
            ch = amb_checked[idx]
            fa = amb_failed[idx]
            amb_passed = not (ch > 0 and fa == ch)
            results.append(
                _make_check(
                    CheckName.date_ambiguous,
                    c.source_name,
                    amb_passed,
                    ch,
                    fa,
                    amb_samples[idx],
                )
            )
        if not c.can_be_empty:
            fa = ne_failed[idx]
            results.append(
                _make_check(
                    CheckName.not_empty,
                    c.source_name,
                    fa == 0,
                    total_rows,
                    fa,
                    ne_samples[idx],
                )
            )

    results.append(
        _make_check(
            CheckName.id_present,
            None,
            has_id,
            1,
            0 if has_id else 1,
            [],
        )
    )
    if has_id:
        results.append(
            _make_check(
                CheckName.id_not_empty,
                None,
                id_not_empty_failed == 0,
                total_rows,
                id_not_empty_failed,
                id_not_empty_samples,
            )
        )
        results.append(
            _make_check(
                CheckName.id_unique,
                None,
                id_unique_failed == 0,
                id_unique_checked,
                id_unique_failed,
                id_unique_samples,
            )
        )

    return results


def decide_suggestion(checks: list[CheckResult], needs_review_for_change: bool) -> Decision:
    """Compute overall suggestion decision from check results and version-diff policy."""
    if any(c.check == CheckName.column_exists and not c.passed for c in checks):
        return Decision.rejected
    if any(not c.passed for c in checks) or needs_review_for_change:
        return Decision.needs_review
    return Decision.approved


def all_data_checks_passed(checks: list[CheckResult]) -> bool:
    """Return True if all mandatory data checks passed (used during human approval)."""
    return all(c.passed for c in checks if c.check in DATA_CHECK_NAMES)
