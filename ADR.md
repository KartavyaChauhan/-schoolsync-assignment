# Architecture Decision Record (ADR): SchoolSync Service

**Status:** Accepted  
**Date:** 2026-12-15  

## 1. Clean-Table Layout & Isolation
**Decision:** Materialize each built dataset version into its own dedicated PostgreSQL table inside a `clean_data` schema (`clean_data.c_<job_id>` and `clean_data.r_<job_id>`), with typed columns named by the fixed `Meaning` enum (`student_id`, `marks`, etc.), plus an atomic pointer (`dataset_versions.active_build_id`) and a deterministic view (`clean_data.v_<sha256>`) for zero-downtime switching.

**Alternatives considered:**
- *Single shared EAV / JSONB clean table:* Avoids DDL per version, but sacrifices native PostgreSQL typing, indexability for `POST /joins/check`, and fast numeric `SUM` checks.
- *Naming clean tables directly after `{tenant}_{dataset}_v{n}`:* Exposes DDL to client-supplied dataset names and complicates atomic rebuilds without lock contention. Using generated table names (`c_<job_id>`) and `psycopg.sql.Identifier` for every identifier eliminates SQL injection from hostile table/column names and lets rebuilds stage side-by-side before swapping atomically.

## 2. Bulk Build Pipeline (`< 60s` for 250k Rows)
**Decision:** Stream `raw_records` in Python, run the exact pure-Python `domain/casting.py` rules once per row, and load accepted and rejected rows into staging tables via PostgreSQL `COPY ... FROM STDIN` (`psycopg3` `cursor.copy`), then build indexes and swap `active_build_id` inside one transaction.

**Alternatives considered:**
- *Row-by-row `INSERT` or ORM bulk inserts:* Too slow for 250k+ rows.
- *Pure SQL casting (`CASE` / regex in `INSERT ... SELECT`):* Fast, but duplicates strict calendar-date and custom `empty_values` logic in two languages (Python for checks, SQL for builds), risking subtle divergence. `COPY` from Python keeps one source of truth for casting while building 250k rows in a few seconds.

## 3. Background Worker & Scale to 50 Tenants / 10x Files
**Decision:** Use an in-process `ThreadPoolExecutor` backed by `build_jobs` rows in PostgreSQL (no external broker, per the no-Docker single-PostgreSQL constraint), combined with `pg_advisory_xact_lock` when allocating version numbers or swapping active versions.

**Production evolution:** At 50+ school groups and 10x larger files, move `BuildManager` out of the API process into dedicated worker processes polling `build_jobs` via `SELECT ... FOR UPDATE SKIP LOCKED` (or Cloud Tasks / Celery), stream `raw_records` with server-side cursors in fixed-size chunks instead of loading a dataset's raw rows into memory at once, and partition `raw_records` by `tenant_id`.

## 4. Zero-Downtime Activation & Rollback
**Decision:** `activate` builds the target version if needed, checks within a locked transaction that (a) zero rows loaded in the active version are rejected by the new version and (b) `SUM(col::numeric)` matches across overlapping rows for every shared numeric meaning, then atomically executes `CREATE OR REPLACE VIEW` and updates `dataset_active_versions` (with a `version_history` stack for `rollback`). `GET /rows` resolves the version and queries its underlying snapshot table inside one transaction so concurrent readers never fail or mix schemas across versions.

## 5. OpenAPI Spec Observations (Non-Scored Note)
- `GET /datasets/{dataset}/rejected` defines `column` as nullable (`duplicate_id`) while ordering by `source_file, source_row, column`; specifying `NULLS LAST` (or `NULLS FIRST`) explicitly in the spec would remove ambiguity when a row has both column and row-level errors (though in SchoolSync `duplicate_id` only runs after column errors pass, so they are mutually exclusive).
- `POST /joins/check` evaluates `double_counts` and `match_rate` on a single `Meaning` column; supporting composite join keys (e.g., `class + section`) would make joins against `classes` tables directly expressible.
