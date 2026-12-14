"""Submit documents, follow their jobs, and download results."""

import asyncio
import base64
import binascii
import uuid
from datetime import datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import Client, ClientDep
from app.api.resources import Resources, ResourcesDep
from app.api.uploads import SUBMISSION_OPENAPI, Submission, read_submission
from app.core.errors import AppError
from app.core.metrics import JOBS_FINISHED, JOBS_SUBMITTED
from app.db import jobs as jobs_db
from app.db.models import JobStatus, OcrJob, OutputFormat
from app.ocr.results import RESULT_FILES, result_key, upload_key
from app.schemas.common import ErrorResponse
from app.schemas.jobs import JobAccepted, JobDetails, JobList
from app.storage.s3 import StorageError
from app.worker.queue import QueueError

logger = structlog.get_logger(__name__)


def _errors(*status_codes: int) -> dict[int | str, dict[str, object]]:
    return {code: {"model": ErrorResponse} for code in status_codes}


router = APIRouter(
    prefix="/api/v1/ocr/jobs", tags=["ocr jobs"], responses=_errors(401, 422, 429, 503)
)


@router.post(
    "",
    status_code=202,
    response_model=JobAccepted,
    responses={
        200: {"model": JobAccepted, "description": "Repeated submission: the original job."},
        **_errors(409, 413, 415),
    },
    openapi_extra=SUBMISSION_OPENAPI,
)
async def submit_job(
    request: Request,
    response: Response,
    resources: ResourcesDep,
    client: ClientDep,
    idempotency_key: Annotated[
        str | None,
        Header(
            min_length=1,
            max_length=255,
            pattern=r"^[\x21-\x7e]+$",
            description="Makes a retry safe: the same key returns the job it first created.",
        ),
    ] = None,
) -> JobAccepted:
    """Accept a document for OCR. The result is not ready yet when this returns."""
    async with resources.session_factory() as session:
        repeated = idempotency_key is not None and await jobs_db.find_by_idempotency_key(
            session, client.id, idempotency_key
        )
        if not repeated:
            # Checked again when the job is stored; this spares a pointless upload.
            await _require_queue_space(session, resources, client)

    async with read_submission(request, resources.settings.max_upload_bytes) as submission:
        job, created = await _store(resources, client, submission, idempotency_key)

    if created:
        JOBS_SUBMITTED.labels(job.file_type).inc()
        await _announce(resources)
    else:
        response.status_code = 200
    logger.info(
        "job_submitted" if created else "job_submission_repeated",
        job_id=str(job.id),
        file_type=job.file_type,
        file_size=job.file_size,
    )
    accepted = JobAccepted.from_job(job)
    response.headers["Location"] = accepted.status_url
    return accepted


@router.get("")
async def list_jobs(
    resources: ResourcesDep,
    client: ClientDep,
    status: JobStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> JobList:
    """This client's jobs, newest first."""
    before = _decode_cursor(cursor) if cursor else None
    async with resources.session_factory() as session:
        jobs = await jobs_db.list_jobs(
            session, client.id, status=status, before=before, limit=limit + 1
        )
    page = jobs[:limit]
    return JobList(
        items=[JobDetails.from_job(job) for job in page],
        next_cursor=_encode_cursor(page[-1]) if len(jobs) > limit else None,
    )


@router.get("/{job_id}", responses=_errors(404))
async def get_job(job_id: uuid.UUID, resources: ResourcesDep, client: ClientDep) -> JobDetails:
    return JobDetails.from_job(await _find(resources, client, job_id))


@router.get(
    "/{job_id}/result",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "The result, in the requested format.",
            "content": {file.media_type.split(";")[0]: {} for file in RESULT_FILES.values()},
        },
        202: {"model": JobDetails, "description": "Not finished yet: the job's status."},
        **_errors(404, 409, 410),
    },
)
async def get_result(
    job_id: uuid.UUID,
    resources: ResourcesDep,
    client: ClientDep,
    output_format: Annotated[
        OutputFormat | None,
        Query(alias="format", description="Defaults to the format chosen at submission."),
    ] = None,
) -> Response:
    job = await _find(resources, client, job_id)
    if job.status in (JobStatus.QUEUED, JobStatus.PROCESSING):
        return JSONResponse(JobDetails.from_job(job).model_dump(mode="json"), status_code=202)
    if job.status == JobStatus.FAILED:
        raise AppError(
            "JOB_FAILED",
            job.error_message or "The document could not be processed.",
            status_code=409,
            details={"job_error_code": job.error_code},
        )
    if job.status == JobStatus.CANCELLED:
        raise AppError("JOB_CANCELLED", "The job was cancelled.", status_code=409)
    if job.files_deleted_at is not None or job.result_storage_key is None:
        raise AppError(
            "RESULT_EXPIRED", "The result was deleted after its retention period.", status_code=410
        )

    chosen = output_format or OutputFormat(job.output_format)
    stored = await asyncio.to_thread(
        resources.storage.open, result_key(job.result_storage_key, chosen)
    )
    return StreamingResponse(
        stored.chunks(),
        media_type=RESULT_FILES[chosen].media_type,
        headers={
            "Content-Length": str(stored.size),
            # The text comes from an untrusted document: browsers must not guess that it is HTML.
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.delete("/{job_id}", responses=_errors(404, 409))
async def cancel_job(job_id: uuid.UUID, resources: ResourcesDep, client: ClientDep) -> JobDetails:
    """Cancel a job that has not started. Cancelling it again has no further effect."""
    async with resources.session_factory.begin() as session:
        cancelled = await jobs_db.cancel_queued(session, client.id, job_id)
    if cancelled is None:
        job = await _find(resources, client, job_id)
        if job.status != JobStatus.CANCELLED:
            raise AppError(
                "JOB_NOT_CANCELLABLE",
                "Only a queued job can be cancelled.",
                status_code=409,
                details={"status": job.status},
            )
        return JobDetails.from_job(job)

    JOBS_FINISHED.labels("cancelled").inc()
    logger.info("job_cancelled", job_id=str(job_id))
    await _discard_upload(resources, cancelled.storage_key)
    return JobDetails.from_job(cancelled)


async def _find(resources: Resources, client: Client, job_id: uuid.UUID) -> OcrJob:
    async with resources.session_factory() as session:
        job = await jobs_db.get_job(session, client.id, job_id)
    if job is None:
        # Also for another client's job, so that its existence is not revealed.
        raise AppError("JOB_NOT_FOUND", "There is no such job.", status_code=404)
    return job


async def _store(
    resources: Resources, client: Client, submission: Submission, idempotency_key: str | None
) -> tuple[OcrJob, bool]:
    """Store the file and the job. Returns the job and whether it is new."""
    options = submission.options
    job_id = uuid.uuid4()
    job = OcrJob(
        id=job_id,
        client_id=client.id,
        idempotency_key=idempotency_key,
        original_filename=submission.filename,
        file_type=submission.file_type.name,
        file_size=submission.size,
        content_sha256=submission.sha256,
        output_format=options.output_format,
        language=options.language,
        encrypted_password=resources.password_cipher.encrypt(options.password)
        if options.password
        else None,
        storage_key=upload_key(job_id, submission.file_type.name),
    )
    if idempotency_key is not None:
        async with resources.session_factory() as session:
            existing = await jobs_db.find_by_idempotency_key(session, client.id, idempotency_key)
        if existing is not None:
            return _same_submission(existing, job), False

    # The file goes first: a job in the database always has its file.
    await asyncio.to_thread(
        resources.storage.put, job.storage_key, submission.file, "application/octet-stream"
    )
    try:
        async with resources.session_factory.begin() as session:
            await jobs_db.lock_client(session, client.id)
            existing = idempotency_key and await jobs_db.find_by_idempotency_key(
                session, client.id, idempotency_key
            )
            if not existing:
                await _require_queue_space(session, resources, client)
                session.add(job)
                await session.flush()
                await session.refresh(job, ["created_at"])
        if existing:
            await _discard_upload(resources, job.storage_key)
            return _same_submission(existing, job), False
    except AppError:
        # Only for known refusals. After a lost database connection the job may have been stored.
        await _discard_upload(resources, job.storage_key)
        raise
    return job, True


def _same_submission(existing: OcrJob, new: OcrJob) -> OcrJob:
    for field in ("content_sha256", "output_format", "language"):
        if getattr(existing, field) != getattr(new, field):
            raise AppError(
                "IDEMPOTENCY_KEY_REUSED",
                "This Idempotency-Key was already used for a different submission.",
                status_code=409,
            )
    return existing


async def _require_queue_space(session: AsyncSession, resources: Resources, client: Client) -> None:
    if await jobs_db.count_queued(session, client.id) >= client.max_queued_jobs:
        raise AppError(
            "TOO_MANY_QUEUED_JOBS",
            f"This API client can have {client.max_queued_jobs} jobs waiting. "
            "Wait for some to start, or cancel them.",
            status_code=429,
            headers={"Retry-After": "30"},
        )
    if await jobs_db.count_queued(session) >= resources.settings.max_queued_jobs_total:
        raise AppError(
            "QUEUE_FULL",
            "The service has too many jobs waiting. Try again later.",
            status_code=503,
            headers={"Retry-After": "60"},
        )


async def _announce(resources: Resources) -> None:
    """Tell a worker about the new job. The job is safe without it: the maintenance process notices
    waiting jobs that no worker was told about."""
    try:
        await asyncio.to_thread(resources.queue.announce)
    except QueueError as exc:
        logger.warning("job_not_announced", error_type=str(exc))


async def _discard_upload(resources: Resources, storage_key: str) -> None:
    """Delete a file no job needs. The request does not fail if that is not possible now."""
    try:
        await asyncio.to_thread(resources.storage.delete, storage_key)
    except StorageError as exc:
        logger.warning("upload_not_deleted", storage_key=storage_key, error_type=str(exc))


def _encode_cursor(job: OcrJob) -> str:
    return base64.urlsafe_b64encode(f"{job.created_at.isoformat()}|{job.id}".encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        created_at, _, job_id = base64.urlsafe_b64decode(cursor).decode().partition("|")
        position = datetime.fromisoformat(created_at), uuid.UUID(job_id)
        if position[0].tzinfo is None:
            raise ValueError("no time zone")
    except (ValueError, binascii.Error):
        raise AppError("INVALID_CURSOR", "The cursor is not valid.", status_code=422) from None
    return position
