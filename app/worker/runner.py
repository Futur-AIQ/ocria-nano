"""Runs one job from claim to result."""

import io
import shutil
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Protocol

import structlog
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core import metrics
from app.core.security import PasswordCipher
from app.core.settings import WorkerSettings
from app.db import processing
from app.db.models import JobStatus, OcrJob
from app.ocr.errors import DocumentError, EngineError
from app.ocr.processor import ProcessedDocument
from app.ocr.results import RESULT_FILES, result_key, result_prefix
from app.storage.s3 import ObjectStorage, StorageError

logger = structlog.get_logger(__name__)

_WORK_DIR_PREFIX = "ocr-job-"


class Processor(Protocol):
    def process(self, source: Path, file_type: str, password: str | None) -> ProcessedDocument: ...


class JobRunner:
    def __init__(
        self,
        settings: WorkerSettings,
        sessions: sessionmaker[Session],
        storage: ObjectStorage,
        processor: Processor,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._storage = storage
        self._processor = processor
        self._cipher = PasswordCipher(settings.document_password_key)

    def run_next(self) -> bool:
        """Run the next job. Returns whether there was one."""
        self._remove_abandoned_files()
        with self._sessions.begin() as session:
            job = processing.claim_next(session, self._settings.job_lease_seconds)
        if job is None:
            return False
        with (
            structlog.contextvars.bound_contextvars(job_id=str(job.id), attempt=job.attempts),
            _Lease(self._sessions, job, self._settings.job_lease_seconds),
        ):
            if job.started_at:
                metrics.QUEUE_WAIT.observe((job.started_at - job.available_at).total_seconds())
            logger.info("job_started", file_type=job.file_type, file_size=job.file_size)
            self._run(job)
        return True

    def _run(self, job: OcrJob) -> None:
        started = time.monotonic()
        try:
            document = self._process(job)
            prefix = self._store(job, document)
        except DocumentError as exc:
            with self._sessions.begin() as session:
                saved = processing.fail(
                    session, job, exc.code, exc.message, time.monotonic() - started
                )
            if saved:
                metrics.JOBS_FINISHED.labels("failed").inc()
                logger.info("job_failed", error_code=exc.code)
            else:
                logger.warning("job_lost_to_another_worker")
            return
        except (EngineError, StorageError) as exc:
            logger.warning("job_attempt_failed", error_type=type(exc).__name__, reason=str(exc))
            metrics.ATTEMPTS_FAILED.labels(type(exc).__name__).inc()
            self._retry(job, started)
            return
        except Exception as exc:
            # A mistake in this service, or a file that a library cannot handle. The message is left
            # out because it can contain parts of the document.
            logger.error(
                "job_attempt_failed",
                error_type=type(exc).__name__,
                frames=[
                    f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
                    for frame in traceback.extract_tb(exc.__traceback__)
                ],
            )
            metrics.ATTEMPTS_FAILED.labels("Unexpected").inc()
            self._retry(job, started)
            return

        duration = time.monotonic() - started
        with self._sessions.begin() as session:
            saved = processing.complete(
                session,
                job,
                result_storage_key=prefix,
                page_count=document.page_count,
                warnings=[warning.model_dump() for warning in document.warnings],
                duration=duration,
            )
        if saved:
            metrics.JOBS_FINISHED.labels("completed").inc()
            metrics.JOB_DURATION.observe(duration)
            metrics.PAGES_PROCESSED.inc(document.page_count)
            logger.info("job_completed", pages=document.page_count, seconds=round(duration, 2))
        else:
            logger.warning("job_lost_to_another_worker")
            self._discard(prefix)

    def _process(self, job: OcrJob) -> ProcessedDocument:
        password = self._cipher.decrypt(job.encrypted_password) if job.encrypted_password else None
        with tempfile.TemporaryDirectory(prefix=_WORK_DIR_PREFIX) as work_dir:
            source = Path(work_dir) / f"input.{job.file_type}"
            self._storage.download(job.storage_key, source)
            return self._processor.process(source, job.file_type, password)

    def _store(self, job: OcrJob, document: ProcessedDocument) -> str:
        prefix = result_prefix(job.id, job.attempts)
        for output_format, content in document.outputs.items():
            self._storage.put(
                result_key(prefix, output_format),
                io.BytesIO(content),
                RESULT_FILES[output_format].media_type,
            )
        return prefix

    def _retry(self, job: OcrJob, started: float) -> None:
        with self._sessions.begin() as session:
            status = processing.retry_or_give_up(
                session,
                job,
                max_attempts=self._settings.job_max_attempts,
                delay_seconds=self._settings.job_retry_delay_seconds,
                duration=time.monotonic() - started,
            )
        if status == JobStatus.FAILED:
            metrics.JOBS_FINISHED.labels("failed").inc()
            logger.error("job_given_up")
        elif status is None:
            logger.warning("job_lost_to_another_worker")

    def _discard(self, prefix: str) -> None:
        try:
            self._storage.delete_all(f"{prefix}/")
        except StorageError as exc:
            # Retention deletes it together with the job's other files.
            logger.warning("result_not_deleted", error_type=str(exc))

    def _remove_abandoned_files(self) -> None:
        """Documents of a worker process that was killed. Nothing that runs can be this old."""
        oldest_in_use = time.time() - 2 * self._settings.job_time_limit_seconds
        for folder in Path(tempfile.gettempdir()).glob("ocr-*"):
            try:
                abandoned = folder.stat().st_mtime < oldest_in_use
            except FileNotFoundError:
                continue  # another process has just finished with it
            if abandoned:
                shutil.rmtree(folder, ignore_errors=True)


class _Lease:
    """Renews a worker's claim on a job in the background, until the job ends."""

    def __init__(self, sessions: sessionmaker[Session], job: OcrJob, lease_seconds: float) -> None:
        self._sessions = sessions
        self._job = job
        self._lease_seconds = lease_seconds
        self._ended = threading.Event()
        self._thread = threading.Thread(target=self._renew, name="job-lease", daemon=True)

    def __enter__(self) -> None:
        self._thread.start()

    def __exit__(self, *_: object) -> None:
        self._ended.set()
        self._thread.join()

    def _renew(self) -> None:
        # Four times per lease, so that a short database failure does not cost the job.
        while not self._ended.wait(self._lease_seconds / 4):
            try:
                with self._sessions.begin() as session:
                    if not processing.renew_lease(session, self._job, self._lease_seconds):
                        return
            except SQLAlchemyError as exc:
                logger.warning(
                    "lease_not_renewed", job_id=str(self._job.id), error_type=type(exc).__name__
                )
