"""Requests per client, counted in Redis so that every API instance shares the count."""

import time

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.errors import AppError

WINDOW_SECONDS = 60

logger = structlog.get_logger(__name__)


async def enforce_rate_limit(redis: Redis, client_id: str, limit: int) -> None:
    """Allow `limit` requests in each clock minute, and raise for any further one."""
    now = int(time.time())
    key = f"ratelimit:{client_id}:{now // WINDOW_SECONDS}"
    try:
        async with redis.pipeline(transaction=True) as pipe:
            count, _ = await pipe.incr(key).expire(key, WINDOW_SECONDS * 2).execute()
    except RedisError as exc:
        # Let requests through: job status and results do not need Redis, and the queue limits,
        # which are kept in PostgreSQL, still bound the work a client can add.
        logger.warning("rate_limit_unavailable", error_type=type(exc).__name__)
        return
    if count > limit:
        retry_after = WINDOW_SECONDS - now % WINDOW_SECONDS
        raise AppError(
            "RATE_LIMIT_EXCEEDED",
            f"This API client is limited to {limit} requests per minute.",
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
