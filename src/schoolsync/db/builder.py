from __future__ import annotations

import logging
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool

from schoolsync.db.pool import dict_cursor
from schoolsync.db.repository import active_view_name, fetch_raw_rows
from schoolsync.domain.casting import cast_value, is_empty_value, trim_raw_value
from schoolsync.domain.models import ColumnSpec, ColumnType, JobStatus, RejectReason

logger = logging.getLogger(__name__)

_PG_TYPE_MAP = {
    ColumnType.text: "TEXT",
    ColumnType.integer: "BIGINT",
    ColumnType.decimal: "NUMERIC",
    ColumnType.date: "DATE",
    ColumnType.boolean: "BOOLEAN",
}


def swap_clean_view(
    cur: psycopg.Cursor[Any], view_name: str, clean_table_name: str, columns: list[ColumnSpec]
) -> None:
    """Atomically replace a view inside the caller's transaction, allowing column & type changes."""
    col_idents = [sql.Identifier("source_file"), sql.Identifier("source_row")] + [
        sql.Identifier(c.meaning.value) for c in columns
    ]
    view_id = sql.Identifier("clean_data", view_name)
    cur.execute(sql.SQL("DROP VIEW IF EXISTS {view}").format(view=view_id))
    cur.execute(
        sql.SQL("CREATE VIEW {view} AS SELECT {cols} FROM {tbl}").format(
            view=view_id,
            cols=sql.SQL(", ").join(col_idents),
            tbl=sql.Identifier("clean_data", clean_table_name),
        )
    )


class BuildManager:
    """Manages background clean-table build jobs using psycopg COPY and atomic swaps."""

    def __init__(self, pool: ConnectionPool, max_workers: int = 2, copy_batch_size: int = 25000):
        self._pool = pool
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="schoolsync-build")
        self._copy_batch_size = copy_batch_size

    def shutdown(self) -> None:
        self._executor.shutdown(wait=True)

    def enqueue_build(self, tenant_id: str, dataset: str, version: int) -> tuple[str, Future[None]]:
        job_id = uuid.uuid4().hex
        with self._pool.connection() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO build_jobs (job_id, tenant_id, dataset, version, status)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (job_id, tenant_id, dataset, version, JobStatus.queued.value),
                )
        future = self._executor.submit(self._run_build_job, job_id, tenant_id, dataset, version)
        return job_id, future

    def build_sync(self, tenant_id: str, dataset: str, version: int) -> str:
        """Enqueue and wait for build completion (used by bonus activate)."""
        job_id, future = self.enqueue_build(tenant_id, dataset, version)
        future.result()
        return job_id

    def _run_build_job(self, job_id: str, tenant_id: str, dataset: str, version: int) -> None:
        clean_tbl = f"c_{job_id}"
        rej_tbl = f"r_{job_id}"
        old_clean_tbl: str | None = None
        old_rej_tbl: str | None = None

        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    conn.execute(
                        "UPDATE build_jobs SET status = %s, updated_at = now() WHERE job_id = %s",
                        (JobStatus.running.value, job_id),
                    )
                with dict_cursor(conn) as cur:
                    cur.execute(
                        """
                        SELECT columns FROM dataset_versions
                        WHERE tenant_id = %s AND dataset = %s AND version = %s
                        """,
                        (tenant_id, dataset, version),
                    )
                    ver_row = cur.fetchone()
                    if not ver_row:
                        raise RuntimeError(f"Version {version} not found for {tenant_id}/{dataset}")
                    columns = [ColumnSpec.model_validate(c) for c in ver_row["columns"]]

                raw_rows = fetch_raw_rows(conn, tenant_id, dataset)
                rows_received = len(raw_rows)

                # Create staging tables outside reader visibility
                col_defs = [
                    sql.SQL("source_file TEXT NOT NULL"),
                    sql.SQL("source_row INTEGER NOT NULL"),
                ]
                for c in columns:
                    pg_type = sql.SQL(_PG_TYPE_MAP[c.type])
                    col_defs.append(sql.SQL("{col} {typ}").format(col=sql.Identifier(c.meaning.value), typ=pg_type))

                with conn.transaction():
                    conn.execute(
                        sql.SQL("CREATE TABLE {tbl} ({defs})").format(
                            tbl=sql.Identifier("clean_data", clean_tbl),
                            defs=sql.SQL(", ").join(col_defs),
                        )
                    )
                    conn.execute(
                        sql.SQL(
                            """
                            CREATE TABLE {tbl} (
                                id          BIGSERIAL PRIMARY KEY,
                                source_file TEXT NOT NULL,
                                source_row  INTEGER NOT NULL,
                                column_name TEXT NULL,
                                value       TEXT NULL,
                                reason      TEXT NOT NULL
                            )
                            """
                        ).format(tbl=sql.Identifier("clean_data", rej_tbl))
                    )

                rows_loaded, rows_rejected = self._stream_and_copy(
                    conn, clean_tbl, rej_tbl, columns, raw_rows
                )

                # Index staging tables before swapping them into view
                with conn.transaction():
                    conn.execute(
                        sql.SQL("CREATE INDEX {idx} ON {tbl} (source_file, source_row)").format(
                            idx=sql.Identifier(f"idx_{job_id}_sr"),
                            tbl=sql.Identifier("clean_data", clean_tbl),
                        )
                    )
                    for idx_i, c in enumerate(columns):
                        if c.part_of_id or c.meaning.value == "student_id":
                            conn.execute(
                                sql.SQL("CREATE INDEX {idx} ON {tbl} ({col})").format(
                                    idx=sql.Identifier(f"idx_{job_id}_c{idx_i}"),
                                    tbl=sql.Identifier("clean_data", clean_tbl),
                                    col=sql.Identifier(c.meaning.value),
                                )
                            )
                    conn.execute(
                        sql.SQL("ANALYZE {tbl}").format(tbl=sql.Identifier("clean_data", clean_tbl))
                    )

                # Atomically swap pointer and record success
                with conn.transaction():
                    with dict_cursor(conn) as cur:
                        cur.execute(
                            """
                            SELECT dv.active_build_id, bj.clean_table_name, bj.rejected_table_name
                            FROM dataset_versions dv
                            LEFT JOIN build_jobs bj ON bj.job_id = dv.active_build_id
                            WHERE dv.tenant_id = %s AND dv.dataset = %s AND dv.version = %s
                            FOR UPDATE OF dv
                            """,
                            (tenant_id, dataset, version),
                        )
                        prev = cur.fetchone()
                        if prev and prev["active_build_id"]:
                            old_clean_tbl = prev["clean_table_name"]
                            old_rej_tbl = prev["rejected_table_name"]

                        cur.execute(
                            """
                            UPDATE dataset_versions
                            SET active_build_id = %s
                            WHERE tenant_id = %s AND dataset = %s AND version = %s
                            """,
                            (job_id, tenant_id, dataset, version),
                        )

                        # Keep bonus active view synced if this version is currently active
                        cur.execute(
                            """
                            SELECT active_version, view_name
                            FROM dataset_active_versions
                            WHERE tenant_id = %s AND dataset = %s
                            """,
                            (tenant_id, dataset),
                        )
                        act = cur.fetchone()
                        if act and int(act["active_version"]) == version:
                            swap_clean_view(cur, act["view_name"], clean_tbl, columns)

                        cur.execute(
                            """
                            UPDATE build_jobs
                            SET status = %s,
                                rows_received = %s,
                                rows_loaded = %s,
                                rows_rejected = %s,
                                clean_table_name = %s,
                                rejected_table_name = %s,
                                updated_at = now()
                            WHERE job_id = %s
                            """,
                            (
                                JobStatus.succeeded.value,
                                rows_received,
                                rows_loaded,
                                rows_rejected,
                                clean_tbl,
                                rej_tbl,
                                job_id,
                            ),
                        )

                # Clean up superseded tables for this version after pointer swap committed
                if old_clean_tbl or old_rej_tbl:
                    with conn.transaction():
                        if old_clean_tbl and old_clean_tbl != clean_tbl:
                            conn.execute(
                                sql.SQL("DROP TABLE IF EXISTS {tbl}").format(
                                    tbl=sql.Identifier("clean_data", old_clean_tbl)
                                )
                            )
                        if old_rej_tbl and old_rej_tbl != rej_tbl:
                            conn.execute(
                                sql.SQL("DROP TABLE IF EXISTS {tbl}").format(
                                    tbl=sql.Identifier("clean_data", old_rej_tbl)
                                )
                            )

                logger.info(
                    "Build succeeded for %s/%s v%s (job=%s, received=%d, loaded=%d, rejected=%d)",
                    tenant_id,
                    dataset,
                    version,
                    job_id,
                    rows_received,
                    rows_loaded,
                    rows_rejected,
                )
        except Exception as exc:
            logger.exception("Build failed for %s/%s v%s (job=%s)", tenant_id, dataset, version, job_id)
            try:
                with self._pool.connection() as conn:
                    with conn.transaction():
                        conn.execute(
                            sql.SQL("DROP TABLE IF EXISTS {tbl}").format(
                                tbl=sql.Identifier("clean_data", clean_tbl)
                            )
                        )
                        conn.execute(
                            sql.SQL("DROP TABLE IF EXISTS {tbl}").format(
                                tbl=sql.Identifier("clean_data", rej_tbl)
                            )
                        )
                        conn.execute(
                            """
                            UPDATE build_jobs
                            SET status = %s, error = %s, updated_at = now()
                            WHERE job_id = %s
                            """,
                            (JobStatus.failed.value, str(exc), job_id),
                        )
            except Exception:
                logger.exception("Failed to record failed build state for job=%s", job_id)

    def _stream_and_copy(
        self,
        conn: psycopg.Connection,
        clean_tbl: str,
        rej_tbl: str,
        columns: list[ColumnSpec],
        raw_rows: list[tuple[str, int, dict[str, Any]]],
    ) -> tuple[int, int]:
        empty_sets = [frozenset(c.empty_values) for c in columns]
        col_meta = [
            (
                c.source_name,
                c.type,
                c.format,
                c.can_be_empty,
                c.part_of_id,
                empty_sets[i],
            )
            for i, c in enumerate(columns)
        ]
        n_cols = len(columns)
        seen_ids: set[tuple[str, ...]] = set()
        has_id = any(c.part_of_id for c in columns)

        clean_cols_sql = sql.SQL(", ").join(
            [sql.Identifier("source_file"), sql.Identifier("source_row")]
            + [sql.Identifier(c.meaning.value) for c in columns]
        )
        clean_copy_stmt = sql.SQL("COPY {tbl} ({cols}) FROM STDIN").format(
            tbl=sql.Identifier("clean_data", clean_tbl),
            cols=clean_cols_sql,
        )
        rej_copy_stmt = sql.SQL(
            "COPY {tbl} (source_file, source_row, column_name, value, reason) FROM STDIN"
        ).format(tbl=sql.Identifier("clean_data", rej_tbl))

        rows_loaded = 0
        rows_rejected = 0
        rej_rows: list[tuple[Any, ...]] = []

        with conn.transaction():
            with conn.cursor() as cur_clean:
                with cur_clean.copy(clean_copy_stmt) as cp_clean:
                    for source_file, source_row, row_data in raw_rows:
                        row_errors: list[tuple[str, int, str | None, str | None, str]] = []
                        casted_vals: list[Any] = [None] * n_cols
                        id_parts: list[str] = []

                        for idx in range(n_cols):
                            src_name, col_type, col_fmt, can_be_empty, part_of_id, empty_set = col_meta[idx]
                            raw_val = row_data.get(src_name)
                            trimmed = trim_raw_value(raw_val)
                            if is_empty_value(trimmed, empty_set):
                                if not can_be_empty or part_of_id:
                                    row_errors.append(
                                        (
                                            source_file,
                                            source_row,
                                            src_name,
                                            trimmed,
                                            RejectReason.empty_not_allowed.value,
                                        )
                                    )
                                casted_vals[idx] = None
                                continue

                            assert trimmed is not None
                            ok, typed_val = cast_value(trimmed, col_type, col_fmt)
                            if not ok:
                                row_errors.append(
                                    (
                                        source_file,
                                        source_row,
                                        src_name,
                                        trimmed,
                                        RejectReason.cannot_convert.value,
                                    )
                                )
                                continue

                            casted_vals[idx] = typed_val
                            if part_of_id:
                                id_parts.append(trimmed)

                        if row_errors:
                            rows_rejected += 1
                            row_errors.sort(key=lambda item: (item[2] or ""))
                            rej_rows.extend(row_errors)
                        elif has_id:
                            id_key = tuple(id_parts)
                            if id_key in seen_ids:
                                rows_rejected += 1
                                rej_rows.append(
                                    (
                                        source_file,
                                        source_row,
                                        None,
                                        None,
                                        RejectReason.duplicate_id.value,
                                    )
                                )
                            else:
                                seen_ids.add(id_key)
                                rows_loaded += 1
                                cp_clean.write_row((source_file, source_row, *casted_vals))
                        else:
                            rows_loaded += 1
                            cp_clean.write_row((source_file, source_row, *casted_vals))

            if rej_rows:
                with conn.cursor() as cur_rej:
                    with cur_rej.copy(rej_copy_stmt) as cp_rej:
                        for rej_tuple in rej_rows:
                            cp_rej.write_row(rej_tuple)

        return rows_loaded, rows_rejected
