from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from schoolsync.api.deps import RequestContextMiddleware
from schoolsync.api.problems import register_exception_handlers
from schoolsync.api.routes import router
from schoolsync.config import Settings, get_settings
from schoolsync.db.builder import BuildManager
from schoolsync.db.pool import create_pool
from schoolsync.logging import configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = create_pool(cfg.database_url)
        build_manager = BuildManager(
            pool=pool,
            max_workers=cfg.build_workers,
            copy_batch_size=cfg.copy_batch_size,
        )
        app.state.settings = cfg
        app.state.pool = pool
        app.state.build_manager = build_manager
        try:
            yield
        finally:
            build_manager.shutdown()
            pool.close()

    app = FastAPI(
        title="SchoolSync Schema Registry & Clean-Table Service",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)
    app.include_router(router)

    @app.get("/health", include_in_schema=False)
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
