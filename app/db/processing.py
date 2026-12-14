"""The life of a job after submission: claimed, finished, tried again, recovered and cleaned up.

Every change is one statement that also checks the state it expects, so workers and the maintenance
process can run at the same time. All times come from the database's clock.
"""

import uuid
from collections.abc import Collection, Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.orm import Session, aliased

from app.db.models import JobStatus, OcrJob

_GAVE_UP = {
    "status": JobStatus.FAILED,
    "error_code": "PROCESSING_FAILED",
    "error_message": "The document could not be processed. Submit it again to retry.",
    "completed_at": func.now(),
    "lease_expires_at": None,
    "encrypted_password": None,
}
_ENDED = (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)


def _in(seconds: float) -> ColumnElement[Any]:
    return func.now() + timedelta(seconds=seconds)


# --- Workers ---


def claim_next(session: Session, lease_seconds: float) -> OcrJob | None:
    """Take the next job, unless another worker is taking it right now.

    Clients take turns: the next job is the oldest one of the client whose last job started longest
    ago. One client with many jobs therefore does not make the others wait for all of them.
    """
    other = aliased(OcrJob)
    clients_last_start = (
        select(func.max(other.started_at))
        .where(other.client_id == OcrJob.client_id)
        .correlate(OcrJob)
        .scalar_subquery()
    )
    job_id = session.scalar(
        select(OcrJob.id)
        .where(OcrJob.status == JobStatus.QUEUED, OcrJob.available_at <= func.now())
        .order_by(clients_last_start.asc().nulls_first(), OcrJob.created_at)
        .limit(1)
        .with_for_update(skip_locked=True, of=OcrJob)
    )
    if job_id is None:
        return None
    return session.scalar(
        update(OcrJob)
        .where(OcrJob.id == job_id)
        .values(
            status=JobStatus.PROCESSING,
            attempts=OcrJob.attempts + 1,
            started_at=func.now(),
            lease_expires_at=_in(lease_seconds),
        )
        .returning(OcrJob)
    )


def _update_claim(session: Session, job: OcrJob, values: dict[str, Any]) -> bool:
    """Change the job only if this worker still holds it."""
    result = session.execute(
        update(OcrJob)
        .where(
            OcrJob.id == job.id,
            OcrJob.status == JobStatus.PROCESSING,
            OcrJob.attempts == job.attempts,
        )
        .values(**values)
    )
    return result.rowcount == 1


def renew_lease(session: Session, job: OcrJob, lease_seconds: float) -> bool:
    return _update_claim(session, job, {"lease_expires_at": _in(lease_seconds)})


def complete(
    session: Session,
    job: OcrJob,
    *,
    result_storage_key: str,
    page_count: int,
    warnings: list[dict[str, Any]],
    duration: float,
) -> bool:
    return _update_claim(
        session,
        job,
        {
            "status": JobStatus.COMPLETED,
            "result_storage_key": result_storage_key,
            "page_count": page_count,
            "warnings": warnings,
            "processing_duration": duration,
            "completed_at": func.now(),
            "lease_expires_at": None,
            "encrypted_password": None,
        },
    )


def fail(session: Session, job: OcrJob, code: str, message: str, duration: float) -> bool:
    values = {"error_code": code, "error_message": message, "processing_duration": duration}
    return _update_claim(session, job, {**_GAVE_UP, **values})


def retry_or_give_up(
    session: Session, job: OcrJob, *, max_attempts: int, delay_seconds: float, duration: float
) -> JobStatus | None:
    """The job's new status, or None if this worker no longer holds it."""
    if job.attempts >= max_attempts:
        values, status = {**_GAVE_UP, "processing_duration": duration}, JobStatus.FAILED
    else:
        status = JobStatus.QUEUED
        values = {
            "status": status,
            "available_at": _in(delay_seconds * job.attempts),
            "lease_expires_at": None,
        }
    return status if _update_claim(session, job, values) else None


# --- Maintenance ---


def recover_lost(session: Session, max_attempts: int) -> tuple[Sequence[uuid.UUID], ...]:
    """Jobs whose worker died: the ones queued again, and the ones given up."""
    lost = (OcrJob.status == JobStatus.PROCESSING, OcrJob.lease_expires_at < func.now())
    given_up = session.scalars(
        update(OcrJob)
        .where(*lost, OcrJob.attempts >= max_attempts)
        .values(**_GAVE_UP)
        .returning(OcrJob.id)
    ).all()
    queued = session.scalars(
        update(OcrJob)
        .where(*lost, OcrJob.attempts < max_attempts)
        .values(status=JobStatus.QUEUED, available_at=func.now(), lease_expires_at=None)
        .returning(OcrJob.id)
    ).all()
    return queued, given_up


def count_ready(session: Session) -> int:
    """Queued jobs that a worker could start now."""
    return (
        session.scalar(
            select(func.count())
            .select_from(OcrJob)
            .where(OcrJob.status == JobStatus.QUEUED, OcrJob.available_at <= func.now())
        )
        or 0
    )


def queue_state(session: Session) -> tuple[dict[str, int], float]:
    """How many jobs are waiting and running, and how long the oldest startable one has waited."""
    counts: dict[str, int] = {JobStatus.QUEUED: 0, JobStatus.PROCESSING: 0}
    rows = session.execute(
        select(OcrJob.status, func.count())
        .where(OcrJob.status.in_(list(counts)))
        .group_by(OcrJob.status)
    )
    counts.update((status, count) for status, count in rows)
    oldest = session.scalar(
        select(func.extract("epoch", func.now() - func.min(OcrJob.available_at))).where(
            OcrJob.status == JobStatus.QUEUED
        )
    )
    return counts, max(0.0, float(oldest or 0))


def find_expired(
    session: Session, *, hours: float, uploads_only: bool, limit: int
) -> Sequence[OcrJob]:
    """Ended jobs whose files are past their retention period and not deleted yet."""
    query = select(OcrJob).where(
        OcrJob.status.in_(_ENDED),
        OcrJob.completed_at < func.now() - timedelta(hours=hours),
        OcrJob.files_deleted_at.is_(None),
    )
    if uploads_only:
        query = query.where(OcrJob.upload_deleted_at.is_(None))
    return session.scalars(query.order_by(OcrJob.completed_at).limit(limit)).all()


def mark_deleted(session: Session, job_ids: Collection[uuid.UUID], *, uploads_only: bool) -> None:
    values: dict[str, Any] = {
        "upload_deleted_at": func.coalesce(OcrJob.upload_deleted_at, func.now())
    }
    if not uploads_only:
        values["files_deleted_at"] = func.now()
    session.execute(update(OcrJob).where(OcrJob.id.in_(job_ids)).values(**values))


def existing_ids(session: Session, job_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    return set(session.scalars(select(OcrJob.id).where(OcrJob.id.in_(job_ids))))
