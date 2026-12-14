"""Identifies the API client behind a request, and applies its rate limit."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

import structlog
from fastapi import Depends, Security
from fastapi.security import APIKeyHeader
from sqlalchemy import select

from app.api.resources import ResourcesDep
from app.core.errors import AppError
from app.core.rate_limit import enforce_rate_limit
from app.core.security import api_key_matches, api_key_prefix
from app.db.models import ApiClient, ApiKey

_header = APIKeyHeader(name="X-API-Key", auto_error=False)


@dataclass(frozen=True)
class Client:
    id: uuid.UUID
    max_queued_jobs: int


async def current_client(
    resources: ResourcesDep, api_key: Annotated[str | None, Security(_header)]
) -> Client:
    settings = resources.settings
    prefix = api_key_prefix(api_key) if api_key else None
    row = None
    if prefix is not None:
        async with resources.session_factory() as session:
            row = (
                await session.execute(
                    select(ApiKey, ApiClient)
                    .join(ApiClient, ApiClient.id == ApiKey.client_id)
                    .where(ApiKey.prefix == prefix)
                )
            ).one_or_none()
    if (
        api_key is None
        or row is None
        or not api_key_matches(api_key, row.ApiKey.key_hash, settings.api_key_pepper)
        or row.ApiKey.revoked_at is not None
        or (row.ApiKey.expires_at is not None and row.ApiKey.expires_at <= datetime.now(UTC))
        or not row.ApiClient.is_active
    ):
        # One answer for every reason, so it does not reveal which keys exist.
        raise AppError("UNAUTHORIZED", "A valid X-API-Key header is required.", status_code=401)

    client: ApiClient = row.ApiClient
    structlog.contextvars.bind_contextvars(client_id=str(client.id))
    await enforce_rate_limit(
        resources.redis,
        str(client.id),
        client.requests_per_minute or settings.requests_per_minute,
    )
    return Client(
        id=client.id,
        max_queued_jobs=client.max_queued_jobs or settings.max_queued_jobs_per_client,
    )


ClientDep = Annotated[Client, Depends(current_client)]
