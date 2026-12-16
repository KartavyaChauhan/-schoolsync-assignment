from __future__ import annotations

import psycopg
from psycopg import sql

from schoolsync.db.pool import dict_cursor
from schoolsync.db.repository import dataset_exists, get_version_build_target
from schoolsync.domain.models import (
    ColumnSpec,
    JoinCheckRequest,
    JoinCheckResult,
    JoinDecision,
    JoinKind,
)


class JoinError(Exception):
    def __init__(self, status_code: int, code: str, title: str, detail: str):
        self.status_code = status_code
        self.code = code
        self.title = title
        self.detail = detail
        super().__init__(detail)


def _resolve_side(
    conn: psycopg.Connection, tenant_id: str, dataset: str, meaning_name: str, requested_version: int | None
) -> tuple[str, ColumnSpec]:
    if not dataset_exists(conn, tenant_id, dataset):
        raise JoinError(404, "not_found", "Dataset not found", f"Dataset '{dataset}' not found for tenant")

    status, info = get_version_build_target(conn, tenant_id, dataset, requested_version)
    if status == "not_found":
        raise JoinError(
            404,
            "not_found",
            "Version not found",
            f"Version {requested_version} not found for dataset '{dataset}'",
        )
    if status == "not_built" or info is None:
        raise JoinError(
            409,
            "not_built",
            "Dataset version not built",
            f"Dataset '{dataset}' has no completed build",
        )

    columns: list[ColumnSpec] = info["columns"]
    match_col = next((c for c in columns if c.meaning.value == meaning_name), None)
    if match_col is None:
        raise JoinError(
            422,
            "invalid_join",
            "Join column not found",
            f"Column '{meaning_name}' is not present in '{dataset}' v{info['version']}",
        )
    return info["clean_table_name"], match_col


def check_join(conn: psycopg.Connection, tenant_id: str, req: JoinCheckRequest) -> JoinCheckResult:
    """Evaluate join cardinality, match rate, and double-counting risk using materialized SQL tables."""
    left_tbl, left_col = _resolve_side(conn, tenant_id, req.left.dataset, req.left.column.value, req.left.version)
    right_tbl, right_col = _resolve_side(conn, tenant_id, req.right.dataset, req.right.column.value, req.right.version)

    if left_col.type != right_col.type:
        raise JoinError(
            422,
            "invalid_join",
            "Join column type mismatch",
            f"Cannot join '{req.left.dataset}.{req.left.column.value}' ({left_col.type.value}) "
            f"with '{req.right.dataset}.{req.right.column.value}' ({right_col.type.value})",
        )

    l_rel = sql.Identifier("clean_data", left_tbl)
    r_rel = sql.Identifier("clean_data", right_tbl)
    l_col_id = sql.Identifier(left_col.meaning.value)
    r_col_id = sql.Identifier(right_col.meaning.value)

    with dict_cursor(conn) as cur:
        cur.execute(
            sql.SQL(
                "SELECT COUNT(*) AS total_rows, COUNT({col}) AS non_empty, COUNT(DISTINCT {col}) AS distinct_non_empty FROM {rel}"
            ).format(col=l_col_id, rel=l_rel)
        )
        l_stats = cur.fetchone()

        cur.execute(
            sql.SQL(
                "SELECT COUNT(*) AS total_rows, COUNT({col}) AS non_empty, COUNT(DISTINCT {col}) AS distinct_non_empty FROM {rel}"
            ).format(col=r_col_id, rel=r_rel)
        )
        r_stats = cur.fetchone()

        cur.execute(
            sql.SQL(
                """
                WITH r_counts AS (
                    SELECT {r_col} AS k, COUNT(*) AS cnt
                    FROM {r_rel}
                    WHERE {r_col} IS NOT NULL
                    GROUP BY {r_col}
                )
                SELECT
                    COUNT(r.k) AS matched_left,
                    COALESCE(BOOL_OR(r.cnt > 1), FALSE) AS double_counts
                FROM {l_rel} l
                LEFT JOIN r_counts r ON l.{l_col} = r.k
                WHERE l.{l_col} IS NOT NULL
                """
            ).format(l_col=l_col_id, r_col=r_col_id, l_rel=l_rel, r_rel=r_rel)
        )
        j_stats = cur.fetchone()

    left_rows = int(l_stats["total_rows"])
    right_rows = int(r_stats["total_rows"])
    left_non_empty = int(l_stats["non_empty"])
    left_unique = int(l_stats["non_empty"]) == int(l_stats["distinct_non_empty"])
    right_unique = int(r_stats["non_empty"]) == int(r_stats["distinct_non_empty"])
    matched_left = int(j_stats["matched_left"])
    double_counts = bool(j_stats["double_counts"])

    match_rate = (matched_left / left_non_empty) if left_non_empty > 0 else 0.0

    if left_unique and right_unique:
        kind = JoinKind.one_to_one
    elif not left_unique and right_unique:
        kind = JoinKind.many_to_one
    elif left_unique and not right_unique:
        kind = JoinKind.one_to_many
    else:
        kind = JoinKind.many_to_many

    decision = JoinDecision.safe if (not double_counts and match_rate >= 0.95) else JoinDecision.unsafe

    return JoinCheckResult(
        left_rows=left_rows,
        right_rows=right_rows,
        left_unique=left_unique,
        right_unique=right_unique,
        match_rate=match_rate,
        kind=kind,
        double_counts=double_counts,
        decision=decision,
    )
