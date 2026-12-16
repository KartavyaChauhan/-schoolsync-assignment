"""Initial SchoolSync schema registry and build metadata tables.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-15
"""
from __future__ import annotations

from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS clean_data;")

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS raw_records (
            id           BIGSERIAL PRIMARY KEY,
            tenant_id    TEXT        NOT NULL,
            dataset      TEXT        NOT NULL,
            source_file  TEXT        NOT NULL,
            source_row   INTEGER     NOT NULL,
            row_data     JSONB       NOT NULL,
            received_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS raw_records_tenant_dataset_idx
            ON raw_records (tenant_id, dataset, source_file, source_row);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS suggestions (
            suggestion_id TEXT        PRIMARY KEY,
            tenant_id     TEXT        NOT NULL,
            dataset       TEXT        NOT NULL,
            columns       JSONB       NOT NULL,
            decision      TEXT        NOT NULL,
            version       INTEGER     NULL,
            change_type   TEXT        NULL,
            checks        JSONB       NOT NULL,
            approved_by   TEXT        NULL,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS suggestions_tenant_dataset_idx
            ON suggestions (tenant_id, dataset, created_at);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dataset_versions (
            id              BIGSERIAL   PRIMARY KEY,
            tenant_id       TEXT        NOT NULL,
            dataset         TEXT        NOT NULL,
            version         INTEGER     NOT NULL,
            change_type     TEXT        NOT NULL,
            columns         JSONB       NOT NULL,
            active_build_id TEXT        NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, dataset, version)
        );
        CREATE INDEX IF NOT EXISTS dataset_versions_lookup_idx
            ON dataset_versions (tenant_id, dataset, version DESC);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS build_jobs (
            job_id              TEXT        PRIMARY KEY,
            tenant_id           TEXT        NOT NULL,
            dataset             TEXT        NOT NULL,
            version             INTEGER     NOT NULL,
            status              TEXT        NOT NULL,
            rows_received       INTEGER     NULL,
            rows_loaded         INTEGER     NULL,
            rows_rejected       INTEGER     NULL,
            clean_table_name    TEXT        NULL,
            rejected_table_name TEXT        NULL,
            error               TEXT        NULL,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS build_jobs_tenant_dataset_version_idx
            ON build_jobs (tenant_id, dataset, version, created_at DESC);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dataset_active_versions (
            tenant_id       TEXT        NOT NULL,
            dataset         TEXT        NOT NULL,
            active_version  INTEGER     NOT NULL,
            version_history JSONB       NOT NULL DEFAULT '[]'::jsonb,
            view_name       TEXT        NOT NULL,
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, dataset)
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS dataset_active_versions;")
    op.execute("DROP TABLE IF EXISTS build_jobs;")
    op.execute("DROP TABLE IF EXISTS dataset_versions;")
    op.execute("DROP TABLE IF EXISTS suggestions;")
    op.execute("DROP SCHEMA IF EXISTS clean_data CASCADE;")
