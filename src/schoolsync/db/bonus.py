from __future__ import annotations

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from schoolsync.db.builder import BuildManager, swap_clean_view
from schoolsync.db.pool import dict_cursor
from schoolsync.db.repository import active_view_name
from schoolsync.domain.models import ColumnSpec, ColumnType


class ActivationError(Exception):
    def __init__(self, status_code: int, code: str, title: str, detail: str):
        self.status_code = status_code
        self.code = code
        self.title = title
        self.detail = detail
        super().__init__(detail)


def activate_version(
    conn: psycopg.Connection,
    build_manager: BuildManager,
    tenant_id: str,
    dataset: str,
    version: int,
) -> int:
    """(Bonus) Build if needed, verify zero row loss and preserved numeric totals, and swap active view atomically."""
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT dv.version, dv.columns, dv.active_build_id, bj.clean_table_name
            FROM dataset_versions dv
            LEFT JOIN build_jobs bj ON bj.job_id = dv.active_build_id
            WHERE dv.tenant_id = %s AND dv.dataset = %s AND dv.version = %s
            """,
            (tenant_id, dataset, version),
        )
        target = cur.fetchone()
    if not target:
        raise ActivationError(404, "not_found", "Version not found", f"Version {version} not found for '{dataset}'")

    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT active_version, version_history, view_name
            FROM dataset_active_versions
            WHERE tenant_id = %s AND dataset = %s
            """,
            (tenant_id, dataset),
        )
        curr_act = cur.fetchone()

    if curr_act and int(curr_act["active_version"]) == version:
        return version

    # Build target version synchronously if not built yet
    clean_tbl = target["clean_table_name"]
    if not target["active_build_id"] or not clean_tbl:
        build_manager.build_sync(tenant_id, dataset, version)
        with dict_cursor(conn) as cur:
            cur.execute(
                """
                SELECT dv.columns, bj.clean_table_name
                FROM dataset_versions dv
                JOIN build_jobs bj ON bj.job_id = dv.active_build_id
                WHERE dv.tenant_id = %s AND dv.dataset = %s AND dv.version = %s
                """,
                (tenant_id, dataset, version),
            )
            reloaded = cur.fetchone()
            if not reloaded or not reloaded["clean_table_name"]:
                raise ActivationError(409, "build_failed", "Build failed", f"Build for version {version} did not succeed")
            clean_tbl = reloaded["clean_table_name"]

    new_cols = [ColumnSpec.model_validate(c) for c in target["columns"]]
    v_name = curr_act["view_name"] if curr_act else active_view_name(tenant_id, dataset)

    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"act:{tenant_id}:{dataset}",))
        with dict_cursor(conn) as cur:
            cur.execute(
                """
                SELECT dav.active_version, dav.version_history, dv.columns, bj.clean_table_name
                FROM dataset_active_versions dav
                JOIN dataset_versions dv
                  ON dv.tenant_id = dav.tenant_id AND dv.dataset = dav.dataset AND dv.version = dav.active_version
                JOIN build_jobs bj ON bj.job_id = dv.active_build_id
                WHERE dav.tenant_id = %s AND dav.dataset = %s
                FOR UPDATE OF dav
                """,
                (tenant_id, dataset),
            )
            locked_act = cur.fetchone()
            if locked_act and int(locked_act["active_version"]) == version:
                return version

            history: list[int] = []
            if locked_act:
                old_ver = int(locked_act["active_version"])
                old_tbl = locked_act["clean_table_name"]
                old_cols = [ColumnSpec.model_validate(c) for c in locked_act["columns"]]
                history = list(locked_act["version_history"] or [])

                # 1. Check no row loaded by active version is rejected by new version
                cur.execute(
                    sql.SQL(
                        """
                        SELECT 1 FROM {old_tbl} o
                        WHERE NOT EXISTS (
                            SELECT 1 FROM {new_tbl} n
                            WHERE n.source_file = o.source_file AND n.source_row = o.source_row
                        )
                        LIMIT 1
                        """
                    ).format(
                        old_tbl=sql.Identifier("clean_data", old_tbl),
                        new_tbl=sql.Identifier("clean_data", clean_tbl),
                    )
                )
                if cur.fetchone() is not None:
                    raise ActivationError(
                        409,
                        "activation_refused",
                        "Activation refused",
                        f"Version {version} rejects rows that were loaded in active version {old_ver}",
                    )

                # 2. Check numeric totals over rows loaded by both
                numeric_types = {ColumnType.integer, ColumnType.decimal}
                old_num = {c.meaning.value for c in old_cols if c.type in numeric_types}
                new_num = {c.meaning.value for c in new_cols if c.type in numeric_types}
                shared_numeric = sorted(old_num & new_num)
                if shared_numeric:
                    sum_checks = [
                        sql.SQL(
                            "COALESCE(SUM(o.{col}::numeric), 0) = COALESCE(SUM(n.{col}::numeric), 0)"
                        ).format(col=sql.Identifier(m))
                        for m in shared_numeric
                    ]
                    cur.execute(
                        sql.SQL(
                            """
                            SELECT {checks}
                            FROM {old_tbl} o
                            JOIN {new_tbl} n
                              ON o.source_file = n.source_file AND o.source_row = n.source_row
                            """
                        ).format(
                            checks=sql.SQL(" AND ").join(sum_checks),
                            old_tbl=sql.Identifier("clean_data", old_tbl),
                            new_tbl=sql.Identifier("clean_data", clean_tbl),
                        )
                    )
                    res = cur.fetchone()
                    if not res or not all(res.values()):
                        raise ActivationError(
                            409,
                            "activation_refused",
                            "Activation refused",
                            f"Numeric column totals differ between version {old_ver} and version {version}",
                        )

                history.append(old_ver)

            # Atomic view swap + active version update
            swap_clean_view(cur, v_name, clean_tbl, new_cols)
            cur.execute(
                """
                INSERT INTO dataset_active_versions (tenant_id, dataset, active_version, version_history, view_name)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, dataset) DO UPDATE
                SET active_version = EXCLUDED.active_version,
                    version_history = EXCLUDED.version_history,
                    view_name = EXCLUDED.view_name,
                    updated_at = now()
                """,
                (tenant_id, dataset, version, Jsonb(history), v_name),
            )

    return version


def rollback_version(conn: psycopg.Connection, tenant_id: str, dataset: str, version: int) -> int:
    """(Bonus) Atomically roll back active view from `version` to the previously active version."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"act:{tenant_id}:{dataset}",))
        with dict_cursor(conn) as cur:
            cur.execute(
                """
                SELECT active_version, version_history, view_name
                FROM dataset_active_versions
                WHERE tenant_id = %s AND dataset = %s
                FOR UPDATE
                """,
                (tenant_id, dataset),
            )
            act = cur.fetchone()
            if not act or int(act["active_version"]) != version:
                raise ActivationError(
                    409,
                    "rollback_refused",
                    "Rollback refused",
                    f"Version {version} is not the currently active version for '{dataset}'",
                )

            history: list[int] = list(act["version_history"] or [])
            if not history:
                raise ActivationError(
                    409,
                    "rollback_refused",
                    "Rollback refused",
                    f"No previous active version to roll back to for '{dataset}'",
                )
            prev_version = int(history.pop())

            cur.execute(
                """
                SELECT dv.columns, bj.clean_table_name
                FROM dataset_versions dv
                JOIN build_jobs bj ON bj.job_id = dv.active_build_id
                WHERE dv.tenant_id = %s AND dv.dataset = %s AND dv.version = %s
                """,
                (tenant_id, dataset, prev_version),
            )
            prev_row = cur.fetchone()
            if not prev_row or not prev_row["clean_table_name"]:
                raise ActivationError(
                    409,
                    "rollback_refused",
                    "Rollback refused",
                    f"Previous version {prev_version} has no built table",
                )

            prev_cols = [ColumnSpec.model_validate(c) for c in prev_row["columns"]]
            swap_clean_view(cur, act["view_name"], prev_row["clean_table_name"], prev_cols)
            cur.execute(
                """
                UPDATE dataset_active_versions
                SET active_version = %s,
                    version_history = %s,
                    updated_at = now()
                WHERE tenant_id = %s AND dataset = %s
                """,
                (prev_version, Jsonb(history), tenant_id, dataset),
            )

    return prev_version
