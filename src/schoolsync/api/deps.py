from __future__ import annotations

import logging
import time
import uuid
from typing import Iterator

import psycopg
from fastapi import Depends, Header, Path, Request
from starlette.middleware.base import BaseHTTPMiddleware

from schoolsync.api.problems import ProblemException
from schoolsync.config import Settings
from schoolsync.db.builder import BuildManager
from schoolsync.logging import request_id_ctx, tenant_id_ctx

logger = logging.getLogger("schoolsync.http")


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Attach a request ID to contextvars and emit structured JSON access logs."""

    async def dispatch(self, request: Request, call_next):
        req_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        token_req = request_id_ctx.set(req_id)
        token_ten = tenant_id_ctx.set(None)
        start = time.perf_counter()
        try:
            response = await call_next(request)
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            response.headers["X-Request-Id"] = req_id
            req_tenant = getattr(request.state, "tenant_id", None)
            if req_tenant:
                tenant_id_ctx.set(req_tenant)
            logger.info(
                "%s %s -> %s (%.2fms)",
                request.method,
                request.url.path,
                response.status_code,
                duration_ms,
            )
            return response
        finally:
            request_id_ctx.reset(token_req)
            tenant_id_ctx.reset(token_ten)


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


def get_db_conn(request: Request) -> Iterator[psycopg.Connection]:
    pool = request.app.state.pool
    with pool.connection() as conn:
        yield conn


def get_build_manager(request: Request) -> BuildManager:
    return request.app.state.build_manager


def require_tenant(
    request: Request,
    tenant: str = Path(..., min_length=1),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    settings: Settings = Depends(get_settings_dep),
) -> str:
    """Enforce API-key authentication and strict tenant isolation in one place."""
    if not x_api_key:
        raise ProblemException(401, "unauthorized", "Unauthorized", "Missing X-Api-Key header")

    key_tenant = settings.api_keys.get(x_api_key)
    if key_tenant is None:
        raise ProblemException(401, "unauthorized", "Unauthorized", "Invalid X-Api-Key")

    tenant_id_ctx.set(key_tenant)
    request.state.tenant_id = key_tenant

    # Cross-tenant access must always return 404 (never 403).
    if key_tenant != tenant:
        raise ProblemException(404, "not_found", "Not found", "Resource not found")

    return tenant
