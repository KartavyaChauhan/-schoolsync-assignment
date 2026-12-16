from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from schoolsync.db.pool import dict_cursor
from schoolsync.domain.casting import cast_value
from schoolsync.domain.models import (
    ChangeType,
    CheckResult,
    ColumnSpec,
    ColumnType,
    Decision,
    JobInfo,
    JobStatus,
    SuggestionResult,
    VersionDetail,
    VersionSummary,
    column_to_storage_dict,
)
from schoolsync.domain.versioning import classify_change


def active_view_name(tenant_id: str, dataset: str) -> str:
    """Return a deterministic, SQL-safe view name for zero-downtime switching."""
    digest = hashlib.sha256(f"{tenant_id}:{dataset}".encode("utf-8")).hexdigest()[:24]
    return f"v_{digest}"


def dataset_exists(conn: psycopg.Connection, tenant_id: str, dataset: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM raw_records WHERE tenant_id = %s AND dataset = %s LIMIT 1",
        (tenant_id, dataset),
    ).fetchone()
    return row is not None


def fetch_raw_rows(
    conn: psycopg.Connection, tenant_id: str, dataset: str
) -> list[tuple[str, int, dict[str, Any]]]:
    """Fetch all raw rows for (tenant_id, dataset) ordered by (source_file, source_row)."""
    rows = conn.execute(
        """
        SELECT source_file, source_row, row_data
        FROM raw_records
        WHERE tenant_id = %s AND dataset = %s
        ORDER BY source_file ASC, source_row ASC
        """,
        (tenant_id, dataset),
    ).fetchall()
    return [(r[0], int(r[1]), r[2]) for r in rows]


def get_latest_version_row(
    conn: psycopg.Connection, tenant_id: str, dataset: str
) -> dict[str, Any] | None:
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT version, change_type, columns, active_build_id, created_at
            FROM dataset_versions
            WHERE tenant_id = %s AND dataset = %s
            ORDER BY version DESC
            LIMIT 1
            """,
            (tenant_id, dataset),
        )
        return cur.fetchone()


def get_latest_version_columns(
    conn: psycopg.Connection, tenant_id: str, dataset: str
) -> list[ColumnSpec] | None:
    row = get_latest_version_row(conn, tenant_id, dataset)
    if not row:
        return None
    return [ColumnSpec.model_validate(c) for c in row["columns"]]


def create_suggestion_record(
    conn: psycopg.Connection,
    tenant_id: str,
    dataset: str,
    columns: list[ColumnSpec],
    checks: list[CheckResult],
    decision: Decision,
    change_type: ChangeType | None,
) -> SuggestionResult:
    """Persist suggestion check results and (if approved) atomically save or reuse version."""
    suggestion_id = uuid.uuid4().hex
    stored_cols = [column_to_storage_dict(c) for c in columns]
    stored_checks = [c.model_dump(mode="json") for c in checks]

    with conn.transaction():
        saved_version: int | None = None
        final_change_type = change_type

        if decision == Decision.approved:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"{tenant_id}:{dataset}",),
            )
            latest = get_latest_version_row(conn, tenant_id, dataset)
            prev_cols = [ColumnSpec.model_validate(c) for c in latest["columns"]] if latest else None
            ct, _ = classify_change(prev_cols, columns)
            final_change_type = ct
            if ct is None and latest is not None:
                saved_version = int(latest["version"])
            else:
                next_ver = (int(latest["version"]) + 1) if latest else 1
                assert ct is not None
                conn.execute(
                    """
                    INSERT INTO dataset_versions (tenant_id, dataset, version, change_type, columns)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (tenant_id, dataset, next_ver, ct.value, Jsonb(stored_cols)),
                )
                saved_version = next_ver

        conn.execute(
            """
            INSERT INTO suggestions (
                suggestion_id, tenant_id, dataset, columns, decision, version, change_type, checks
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                suggestion_id,
                tenant_id,
                dataset,
                Jsonb(stored_cols),
                decision.value,
                saved_version,
                final_change_type.value if final_change_type else None,
                Jsonb(stored_checks),
            ),
        )

    return SuggestionResult(
        suggestion_id=suggestion_id,
        dataset=dataset,
        decision=decision,
        version=saved_version,
        change_type=final_change_type,
        checks=checks,
    )


def get_suggestion(
    conn: psycopg.Connection, tenant_id: str, suggestion_id: str
) -> dict[str, Any] | None:
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT suggestion_id, tenant_id, dataset, columns, decision, version, change_type, checks
            FROM suggestions
            WHERE tenant_id = %s AND suggestion_id = %s
            """,
            (tenant_id, suggestion_id),
        )
        return cur.fetchone()


def approve_suggestion_record(
    conn: psycopg.Connection,
    tenant_id: str,
    suggestion_id: str,
    dataset: str,
    merged_columns: list[ColumnSpec],
    checks: list[CheckResult],
    approved_by: str | None,
) -> SuggestionResult:
    """Save an approved suggestion and create (or reuse) a dataset version in one transaction."""
    stored_cols = [column_to_storage_dict(c) for c in merged_columns]
    stored_checks = [c.model_dump(mode="json") for c in checks]

    with conn.transaction():
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (f"{tenant_id}:{dataset}",),
        )
        latest = get_latest_version_row(conn, tenant_id, dataset)
        prev_cols = [ColumnSpec.model_validate(c) for c in latest["columns"]] if latest else None
        ct, _ = classify_change(prev_cols, merged_columns)

        if ct is None and latest is not None:
            saved_version = int(latest["version"])
        else:
            next_ver = (int(latest["version"]) + 1) if latest else 1
            assert ct is not None
            conn.execute(
                """
                INSERT INTO dataset_versions (tenant_id, dataset, version, change_type, columns)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (tenant_id, dataset, next_ver, ct.value, Jsonb(stored_cols)),
            )
            saved_version = next_ver

        conn.execute(
            """
            UPDATE suggestions
            SET columns = %s,
                decision = %s,
                version = %s,
                change_type = %s,
                checks = %s,
                approved_by = %s,
                updated_at = now()
            WHERE tenant_id = %s AND suggestion_id = %s
            """,
            (
                Jsonb(stored_cols),
                Decision.approved.value,
                saved_version,
                ct.value if ct else None,
                Jsonb(stored_checks),
                approved_by,
                tenant_id,
                suggestion_id,
            ),
        )

    return SuggestionResult(
        suggestion_id=suggestion_id,
        dataset=dataset,
        decision=Decision.approved,
        version=saved_version,
        change_type=ct,
        checks=checks,
    )


def list_versions(conn: psycopg.Connection, tenant_id: str, dataset: str) -> list[VersionSummary]:
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT version, change_type, created_at
            FROM dataset_versions
            WHERE tenant_id = %s AND dataset = %s
            ORDER BY version ASC
            """,
            (tenant_id, dataset),
        )
        rows = cur.fetchall()
    return [
        VersionSummary(
            version=int(r["version"]),
            change_type=ChangeType(r["change_type"]),
            created_at=r["created_at"],
        )
        for r in rows
    ]


def get_version_detail(
    conn: psycopg.Connection, tenant_id: str, dataset: str, version: int
) -> VersionDetail | None:
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT dataset, version, change_type, columns, created_at
            FROM dataset_versions
            WHERE tenant_id = %s AND dataset = %s AND version = %s
            """,
            (tenant_id, dataset, version),
        )
        r = cur.fetchone()
    if not r:
        return None
    return VersionDetail(
        dataset=r["dataset"],
        version=int(r["version"]),
        change_type=ChangeType(r["change_type"]),
        columns=[ColumnSpec.model_validate(c) for c in r["columns"]],
        created_at=r["created_at"],
    )


def get_version_build_target(
    conn: psycopg.Connection, tenant_id: str, dataset: str, requested_version: int | None
) -> tuple[str, dict[str, Any] | None]:
    """Resolve version and its completed build metadata.

    Returns (status, info_dict) where status is one of:
      'ok'          -> info_dict has version, columns, clean_table_name, rejected_table_name, use_view, view_name
      'not_found'   -> requested version does not exist
      'not_built'   -> version exists (or dataset exists) but has no completed build
    """
    with dict_cursor(conn) as cur:
        if requested_version is not None:
            cur.execute(
                """
                SELECT dv.version, dv.columns, dv.active_build_id,
                       bj.clean_table_name, bj.rejected_table_name
                FROM dataset_versions dv
                LEFT JOIN build_jobs bj ON bj.job_id = dv.active_build_id
                WHERE dv.tenant_id = %s AND dv.dataset = %s AND dv.version = %s
                """,
                (tenant_id, dataset, requested_version),
            )
            r = cur.fetchone()
            if not r:
                return "not_found", None
            if not r["active_build_id"] or not r["clean_table_name"]:
                return "not_built", None
            return "ok", {
                "version": int(r["version"]),
                "columns": [ColumnSpec.model_validate(c) for c in r["columns"]],
                "clean_table_name": r["clean_table_name"],
                "rejected_table_name": r["rejected_table_name"],
                "use_view": False,
                "view_name": None,
            }

        # No version specified: check active version (bonus) first.
        cur.execute(
            """
            SELECT dav.active_version, dav.view_name, dv.columns,
                   bj.clean_table_name, bj.rejected_table_name
            FROM dataset_active_versions dav
            JOIN dataset_versions dv
              ON dv.tenant_id = dav.tenant_id AND dv.dataset = dav.dataset AND dv.version = dav.active_version
            LEFT JOIN build_jobs bj ON bj.job_id = dv.active_build_id
            WHERE dav.tenant_id = %s AND dav.dataset = %s
            """,
            (tenant_id, dataset),
        )
        act = cur.fetchone()
        if act and act["clean_table_name"]:
            return "ok", {
                "version": int(act["active_version"]),
                "columns": [ColumnSpec.model_validate(c) for c in act["columns"]],
                "clean_table_name": act["clean_table_name"],
                "rejected_table_name": act["rejected_table_name"],
                "use_view": True,
                "view_name": act["view_name"],
            }

        # Otherwise highest version with a completed build.
        cur.execute(
            """
            SELECT dv.version, dv.columns, dv.active_build_id,
                   bj.clean_table_name, bj.rejected_table_name
            FROM dataset_versions dv
            JOIN build_jobs bj ON bj.job_id = dv.active_build_id
            WHERE dv.tenant_id = %s AND dv.dataset = %s AND dv.active_build_id IS NOT NULL
            ORDER BY dv.version DESC
            LIMIT 1
            """,
            (tenant_id, dataset),
        )
        r = cur.fetchone()
        if not r or not r["clean_table_name"]:
            return "not_built", None
        return "ok", {
            "version": int(r["version"]),
            "columns": [ColumnSpec.model_validate(c) for c in r["columns"]],
            "clean_table_name": r["clean_table_name"],
            "rejected_table_name": r["rejected_table_name"],
            "use_view": False,
            "view_name": None,
        }


def get_job(conn: psycopg.Connection, tenant_id: str, job_id: str) -> JobInfo | None:
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT job_id, dataset, version, status, rows_received, rows_loaded, rows_rejected, error
            FROM build_jobs
            WHERE tenant_id = %s AND job_id = %s
            """,
            (tenant_id, job_id),
        )
        r = cur.fetchone()
    if not r:
        return None
    return JobInfo(
        job_id=r["job_id"],
        dataset=r["dataset"],
        version=int(r["version"]),
        status=JobStatus(r["status"]),
        rows_received=r["rows_received"],
        rows_loaded=r["rows_loaded"],
        rows_rejected=r["rows_rejected"],
        error=r["error"],
    )


def encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str) -> dict[str, Any]:
    raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
    return json.loads(raw.decode("utf-8"))


def _serialize_clean_value(val: Any, col_type: ColumnType) -> Any:
    if val is None:
        return None
    if col_type == ColumnType.integer:
        return int(val)
    if col_type == ColumnType.decimal:
        return float(val) if isinstance(val, Decimal) else val
    if col_type == ColumnType.boolean:
        return bool(val)
    if col_type == ColumnType.date:
        return val.isoformat() if isinstance(val, date) else str(val)
    return str(val)


def fetch_clean_rows_page(
    conn: psycopg.Connection,
    build_info: dict[str, Any],
    limit: int,
    cursor: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    columns: list[ColumnSpec] = build_info["columns"]
    target_rel = (
        sql.Identifier("clean_data", build_info["view_name"])
        if build_info["use_view"]
        else sql.Identifier("clean_data", build_info["clean_table_name"])
    )

    select_cols = [sql.Identifier("source_file"), sql.Identifier("source_row")] + [
        sql.Identifier(c.meaning.value) for c in columns
    ]
    cols_sql = sql.SQL(", ").join(select_cols)

    params: list[Any] = []
    where_sql = sql.SQL("")
    if cursor:
        cur_data = decode_cursor(cursor)
        last_file = str(cur_data["f"])
        last_row = int(cur_data["r"])
        where_sql = sql.SQL("WHERE (source_file, source_row) > (%s, %s)")
        params.extend([last_file, last_row])

    params.append(limit + 1)
    query = sql.SQL(
        "SELECT {cols} FROM {rel} {where} ORDER BY source_file ASC, source_row ASC LIMIT %s"
    ).format(cols=cols_sql, rel=target_rel, where=where_sql)

    with dict_cursor(conn) as cur:
        cur.execute(query, params)
        raw_rows = cur.fetchall()

    has_more = len(raw_rows) > limit
    page_rows = raw_rows[:limit]

    out: list[dict[str, Any]] = []
    for r in page_rows:
        item: dict[str, Any] = {
            "source_file": r["source_file"],
            "source_row": int(r["source_row"]),
        }
        for c in columns:
            m = c.meaning.value
            item[m] = _serialize_clean_value(r[m], c.type)
        out.append(item)

    next_cursor = None
    if has_more and page_rows:
        last = page_rows[-1]
        next_cursor = encode_cursor({"f": last["source_file"], "r": int(last["source_row"])})
    return out, next_cursor


def fetch_rejected_page(
    conn: psycopg.Connection,
    build_info: dict[str, Any],
    limit: int,
    cursor: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    rej_rel = sql.Identifier("clean_data", build_info["rejected_table_name"])
    params: list[Any] = []
    where_sql = sql.SQL("")
    if cursor:
        cur_data = decode_cursor(cursor)
        last_id = int(cur_data["id"])
        where_sql = sql.SQL("WHERE id > %s")
        params.append(last_id)

    params.append(limit + 1)
    query = sql.SQL(
        """
        SELECT id, source_file, source_row, column_name, value, reason
        FROM {rel}
        {where}
        ORDER BY id ASC
        LIMIT %s
        """
    ).format(rel=rej_rel, where=where_sql)

    with dict_cursor(conn) as cur:
        cur.execute(query, params)
        raw_rows = cur.fetchall()

    has_more = len(raw_rows) > limit
    page_rows = raw_rows[:limit]

    items = [
        {
            "source_file": r["source_file"],
            "source_row": int(r["source_row"]),
            "column": r["column_name"],
            "value": r["value"],
            "reason": r["reason"],
        }
        for r in page_rows
    ]

    next_cursor = None
    if has_more and page_rows:
        next_cursor = encode_cursor({"id": int(page_rows[-1]["id"])})
    return items, next_cursor
