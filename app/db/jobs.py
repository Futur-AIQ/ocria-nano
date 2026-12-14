"""Queries on OCR jobs. Every one that serves a client is limited to that client's own jobs."""

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ApiClient, JobStatus, OcrJob


async def get_job(session: AsyncSession, client_id: uuid.UUID, job_id: uuid.UUID) -> OcrJob | None:
    return await session.scalar(
        select(OcrJob).where(OcrJob.id == job_id, OcrJob.client_id == client_id)
    )


async def find_by_idempotency_key(
    session: AsyncSession, client_id: uuid.UUID, key: str
) -> OcrJob | None:
    return await session.scalar(
        select(OcrJob).where(OcrJob.client_id == client_id, OcrJob.idempotency_key == key)
    )


async def list_jobs(
    session: AsyncSession,
    client_id: uuid.UUID,
    *,
    status: JobStatus | None,
    before: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> Sequence[OcrJob]:
    """Newest first, starting after the job that `before` identifies."""
    query = select(OcrJob).where(OcrJob.client_id == client_id)
    if status is not None:
        query = query.where(OcrJob.status == status)
    if before is not None:
        query = query.where(tuple_(OcrJob.created_at, OcrJob.id) < before)
    query = query.order_by(OcrJob.created_at.desc(), OcrJob.id.desc()).limit(limit)
    return (await session.scalars(query)).all()


async def count_queued(session: AsyncSession, client_id: uuid.UUID | None = None) -> int:
    query = select(func.count()).select_from(OcrJob).where(OcrJob.status == JobStatus.QUEUED)
    if client_id is not None:
        query = query.where(OcrJob.client_id == client_id)
    return await session.scalar(query) or 0


async def lock_client(session: AsyncSession, client_id: uuid.UUID) -> None:
    """Make submissions from one client take turns until this transaction ends."""
    await session.execute(
        select(ApiClient.id).where(ApiClient.id == client_id).with_for_update(key_share=True)
    )


async def cancel_queued(
    session: AsyncSession, client_id: uuid.UUID, job_id: uuid.UUID
) -> OcrJob | None:
    """Cancel the job if it is still queued. A worker claims jobs with the same condition, so only
    one of the two can succeed."""
    return await session.scalar(
        update(OcrJob)
        .where(
            OcrJob.id == job_id,
            OcrJob.client_id == client_id,
            OcrJob.status == JobStatus.QUEUED,
        )
        .values(status=JobStatus.CANCELLED, completed_at=func.now(), encrypted_password=None)
        .returning(OcrJob)
    )
