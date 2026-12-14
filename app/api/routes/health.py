import asyncio
from collections.abc import Awaitable

import structlog
from fastapi import APIRouter, Response, status
from sqlalchemy import text

from app.api.resources import Resources, ResourcesDep
from app.schemas.common import HealthResponse, ReadinessResponse

router = APIRouter(tags=["health"])
logger = structlog.get_logger(__name__)


async def _check_postgres(resources: Resources) -> None:
    # Reading the migration table also fails when the schema was never created.
    async with resources.engine.connect() as connection:
        await connection.execute(text("SELECT version_num FROM alembic_version"))


async def _check_redis(resources: Resources) -> None:
    await resources.redis.ping()


async def _check_storage(resources: Resources) -> None:
    await asyncio.to_thread(resources.storage.check)


async def _passes(name: str, check: Awaitable[None], timeout_seconds: float) -> bool:
    try:
        async with asyncio.timeout(timeout_seconds):
            await check
    except Exception as exc:
        # Only the type: driver messages can contain hosts, user names and connection details.
        logger.warning("readiness_check_failed", check=name, error_type=type(exc).__name__)
        return False
    return True


@router.get("/health")
async def health() -> HealthResponse:
    """The process is up. Does not look at dependencies."""
    return HealthResponse()


@router.get("/health/ready", responses={503: {"model": ReadinessResponse}})
async def ready(resources: ResourcesDep, response: Response) -> ReadinessResponse:
    """The service can do useful work: PostgreSQL, Redis and object storage all respond."""
    checks = {
        "postgres": _check_postgres(resources),
        "redis": _check_redis(resources),
        "storage": _check_storage(resources),
    }
    timeout = resources.settings.readiness_timeout_seconds
    passed = await asyncio.gather(*(_passes(name, c, timeout) for name, c in checks.items()))
    if not all(passed):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status="ready" if all(passed) else "not_ready",
        checks={n: "ok" if ok else "failed" for n, ok in zip(checks, passed, strict=True)},
    )
