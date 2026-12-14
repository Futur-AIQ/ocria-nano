"""API entry point: `uvicorn --factory app.main:create_app`."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.errors import register_error_handlers
from app.api.resources import Resources
from app.api.routes import health, jobs
from app.core.logging import configure_logging
from app.core.metrics import serve_metrics
from app.core.settings import ApiSettings, get_api_settings
from app.middleware.request_context import REQUEST_ID_HEADER, RequestContextMiddleware

logger = structlog.get_logger(__name__)


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    settings = settings or get_api_settings()
    configure_logging(level=settings.log_level, service=f"{settings.service_name}-api")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.resources = Resources.create(settings)
        metrics_server = serve_metrics(settings.metrics_port)
        logger.info("api_started")
        try:
            yield
        finally:
            if metrics_server:
                metrics_server.shutdown()
                metrics_server.server_close()
            await app.state.resources.close()
            logger.info("api_stopped")

    app = FastAPI(
        title="OCR Service",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )
    register_error_handlers(app)
    if settings.cors_allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allowed_origins,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Content-Type", "Idempotency-Key", "X-API-Key", REQUEST_ID_HEADER],
            expose_headers=[REQUEST_ID_HEADER, "Location", "Retry-After"],
        )
    app.add_middleware(RequestContextMiddleware)  # added last, so it runs first
    app.include_router(health.router)
    app.include_router(jobs.router)
    return app
