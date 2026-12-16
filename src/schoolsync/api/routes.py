from __future__ import annotations

import re

import psycopg
from fastapi import APIRouter, Depends, Path, Query, status

from schoolsync.api.deps import get_build_manager, get_db_conn, require_tenant
from schoolsync.api.problems import ProblemException
from schoolsync.db import bonus, joins, repository
from schoolsync.db.builder import BuildManager
from schoolsync.domain.checks import all_data_checks_passed, decide_suggestion, evaluate_suggestion
from schoolsync.domain.models import (
    ApprovalInput,
    CheckResult,
    ColumnSpec,
    Decision,
    JobInfo,
    JoinCheckRequest,
    JoinCheckResult,
    SuggestionInput,
    SuggestionResult,
    VersionDetail,
    apply_approval_overrides,
)
from schoolsync.domain.versioning import classify_change

router = APIRouter(prefix="/v1/tenants/{tenant}")

_DATASET_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _ensure_dataset_exists(conn: psycopg.Connection, tenant: str, dataset: str) -> None:
    if not _DATASET_RE.match(dataset) or not repository.dataset_exists(conn, tenant, dataset):
        raise ProblemException(404, "not_found", "Dataset not found", f"Dataset '{dataset}' not found")


@router.post("/suggestions", status_code=status.HTTP_201_CREATED, response_model=SuggestionResult)
def create_suggestion(
    payload: SuggestionInput,
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> SuggestionResult:
    if payload.tenant_id is not None and payload.tenant_id != tenant:
        raise ProblemException(
            422,
            "invalid_suggestion",
            "Tenant mismatch",
            f"Body tenant_id '{payload.tenant_id}' does not match path tenant '{tenant}'",
        )

    _ensure_dataset_exists(conn, tenant, payload.dataset)

    raw_rows = repository.fetch_raw_rows(conn, tenant, payload.dataset)
    checks = evaluate_suggestion(payload.columns, raw_rows)

    prev_cols = repository.get_latest_version_columns(conn, tenant, payload.dataset)
    change_type, needs_review_for_change = classify_change(prev_cols, payload.columns)
    decision = decide_suggestion(checks, needs_review_for_change)

    return repository.create_suggestion_record(
        conn=conn,
        tenant_id=tenant,
        dataset=payload.dataset,
        columns=payload.columns,
        checks=checks,
        decision=decision,
        change_type=change_type,
    )


@router.get("/suggestions/{suggestion_id}", response_model=SuggestionResult)
def get_suggestion(
    suggestion_id: str = Path(..., min_length=1),
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> SuggestionResult:
    row = repository.get_suggestion(conn, tenant, suggestion_id)
    if not row:
        raise ProblemException(404, "not_found", "Suggestion not found", f"Suggestion '{suggestion_id}' not found")

    return SuggestionResult(
        suggestion_id=row["suggestion_id"],
        dataset=row["dataset"],
        decision=Decision(row["decision"]),
        version=row["version"],
        change_type=row["change_type"],
        checks=[CheckResult.model_validate(c) for c in row["checks"]],
    )


@router.post("/suggestions/{suggestion_id}/approve", response_model=SuggestionResult)
def approve_suggestion(
    payload: ApprovalInput,
    suggestion_id: str = Path(..., min_length=1),
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> SuggestionResult:
    row = repository.get_suggestion(conn, tenant, suggestion_id)
    if not row:
        raise ProblemException(404, "not_found", "Suggestion not found", f"Suggestion '{suggestion_id}' not found")

    if row["decision"] == Decision.approved.value:
        raise ProblemException(
            409,
            "already_approved",
            "Suggestion already approved",
            f"Suggestion '{suggestion_id}' has already been approved",
        )

    base_cols = [ColumnSpec.model_validate(c) for c in row["columns"]]
    try:
        merged_cols = apply_approval_overrides(base_cols, payload.columns)
    except ValueError as exc:
        raise ProblemException(422, "invalid_approval", "Invalid column override", str(exc)) from exc

    dataset = row["dataset"]
    raw_rows = repository.fetch_raw_rows(conn, tenant, dataset)
    checks = evaluate_suggestion(merged_cols, raw_rows)

    prev_cols = repository.get_latest_version_columns(conn, tenant, dataset)
    change_type, needs_review_for_change = classify_change(prev_cols, merged_cols)

    if not all_data_checks_passed(checks):
        failed_result = SuggestionResult(
            suggestion_id=suggestion_id,
            dataset=dataset,
            decision=decide_suggestion(checks, needs_review_for_change),
            version=None,
            change_type=change_type,
            checks=checks,
        )
        raise ProblemException(
            409,
            "data_checks_failed",
            "Approval refused: data checks failed",
            "One or more mandatory data checks still fail after applying overrides",
            extra={"result": failed_result.model_dump(mode="json")},
        )

    return repository.approve_suggestion_record(
        conn=conn,
        tenant_id=tenant,
        suggestion_id=suggestion_id,
        dataset=dataset,
        merged_columns=merged_cols,
        checks=checks,
        approved_by=payload.approved_by,
    )


@router.get("/datasets/{dataset}/versions")
def list_dataset_versions(
    dataset: str,
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> dict:
    _ensure_dataset_exists(conn, tenant, dataset)
    versions = repository.list_versions(conn, tenant, dataset)
    return {
        "dataset": dataset,
        "versions": [v.model_dump(mode="json") for v in versions],
    }


@router.get("/datasets/{dataset}/versions/{version}", response_model=VersionDetail)
def get_dataset_version(
    dataset: str,
    version: int = Path(..., ge=1),
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> VersionDetail:
    _ensure_dataset_exists(conn, tenant, dataset)
    detail = repository.get_version_detail(conn, tenant, dataset, version)
    if not detail:
        raise ProblemException(404, "not_found", "Version not found", f"Version {version} not found for '{dataset}'")
    return detail


@router.post("/datasets/{dataset}/builds", status_code=status.HTTP_202_ACCEPTED)
def start_build(
    dataset: str,
    body: dict,
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
    build_manager: BuildManager = Depends(get_build_manager),
) -> dict:
    version = body.get("version") if isinstance(body, dict) else None
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ProblemException(422, "validation_error", "Validation failed", "version must be a positive integer")

    _ensure_dataset_exists(conn, tenant, dataset)
    detail = repository.get_version_detail(conn, tenant, dataset, version)
    if not detail:
        raise ProblemException(404, "not_found", "Version not found", f"Version {version} not found for '{dataset}'")

    job_id, _ = build_manager.enqueue_build(tenant, dataset, version)
    return {"job_id": job_id}


@router.get("/jobs/{job_id}", response_model=JobInfo)
def get_build_job(
    job_id: str,
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> JobInfo:
    job = repository.get_job(conn, tenant, job_id)
    if not job:
        raise ProblemException(404, "not_found", "Job not found", f"Job '{job_id}' not found")
    return job


@router.get("/datasets/{dataset}/rows")
def get_clean_rows(
    dataset: str,
    version: int | None = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=1000),
    cursor: str | None = Query(default=None),
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> dict:
    _ensure_dataset_exists(conn, tenant, dataset)

    with conn.transaction():
        status_code, info = repository.get_version_build_target(conn, tenant, dataset, version)
        if status_code == "not_found":
            raise ProblemException(404, "not_found", "Version not found", f"Version {version} not found")
        if status_code == "not_built" or info is None:
            raise ProblemException(
                409,
                "not_built",
                "Version not built",
                f"Dataset '{dataset}' has no completed build for the requested version",
            )

        # Read directly from clean_table_name resolved in this transaction so concurrent
        # activate/rollback never mixes columns from one version with rows from another.
        snapshot_info = dict(info)
        snapshot_info["use_view"] = False

        try:
            rows, next_cursor = repository.fetch_clean_rows_page(conn, snapshot_info, limit, cursor)
        except Exception as exc:
            if cursor is not None:
                raise ProblemException(422, "invalid_cursor", "Invalid cursor", "Malformed pagination cursor") from exc
            raise

    return {
        "dataset": dataset,
        "version": info["version"],
        "rows": rows,
        "next_cursor": next_cursor,
    }


@router.get("/datasets/{dataset}/rejected")
def get_rejected_rows(
    dataset: str,
    version: int = Query(..., ge=1),
    limit: int = Query(default=100, ge=1, le=1000),
    cursor: str | None = Query(default=None),
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> dict:
    _ensure_dataset_exists(conn, tenant, dataset)

    status_code, info = repository.get_version_build_target(conn, tenant, dataset, version)
    if status_code == "not_found":
        raise ProblemException(404, "not_found", "Version not found", f"Version {version} not found")
    if status_code == "not_built" or info is None:
        raise ProblemException(
            409,
            "not_built",
            "Version not built",
            f"Version {version} of '{dataset}' has no completed build",
        )

    try:
        items, next_cursor = repository.fetch_rejected_page(conn, info, limit, cursor)
    except Exception as exc:
        if cursor is not None:
            raise ProblemException(422, "invalid_cursor", "Invalid cursor", "Malformed pagination cursor") from exc
        raise

    return {
        "dataset": dataset,
        "version": info["version"],
        "items": items,
        "next_cursor": next_cursor,
    }


@router.post("/joins/check", response_model=JoinCheckResult)
def check_join_endpoint(
    payload: JoinCheckRequest,
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> JoinCheckResult:
    try:
        return joins.check_join(conn, tenant, payload)
    except joins.JoinError as exc:
        raise ProblemException(exc.status_code, exc.code, exc.title, exc.detail) from exc


@router.post("/datasets/{dataset}/versions/{version}/activate")
def activate_dataset_version(
    dataset: str,
    version: int = Path(..., ge=1),
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
    build_manager: BuildManager = Depends(get_build_manager),
) -> dict:
    _ensure_dataset_exists(conn, tenant, dataset)
    try:
        active_ver = bonus.activate_version(conn, build_manager, tenant, dataset, version)
    except bonus.ActivationError as exc:
        raise ProblemException(exc.status_code, exc.code, exc.title, exc.detail) from exc
    return {"dataset": dataset, "active_version": active_ver}


@router.post("/datasets/{dataset}/versions/{version}/rollback")
def rollback_dataset_version(
    dataset: str,
    version: int = Path(..., ge=1),
    tenant: str = Depends(require_tenant),
    conn: psycopg.Connection = Depends(get_db_conn),
) -> dict:
    _ensure_dataset_exists(conn, tenant, dataset)
    detail = repository.get_version_detail(conn, tenant, dataset, version)
    if not detail:
        raise ProblemException(404, "not_found", "Version not found", f"Version {version} not found")
    try:
        active_ver = bonus.rollback_version(conn, tenant, dataset, version)
    except bonus.ActivationError as exc:
        raise ProblemException(exc.status_code, exc.code, exc.title, exc.detail) from exc
    return {"dataset": dataset, "active_version": active_ver}
