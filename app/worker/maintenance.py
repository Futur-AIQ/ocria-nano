"""Keeps jobs moving and deletes old files: `python -m app.worker.maintenance`.

One process is enough. Running more does no harm, because every step can safely be repeated.
"""

import signal
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path

import structlog
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core import metrics
from app.core.logging import configure_logging
from app.core.settings import MaintenanceSettings, get_maintenance_settings
from app.db import processing
from app.db.session import create_sync_engine
from app.ocr.results import JOBS_PREFIX, job_id_of, job_prefix
from app.storage.s3 import ObjectStorage, StorageError
from app.worker.queue import JobQueue, QueueError

logger = structlog.get_logger(__name__)

# Updated after every round; the container's health check looks at its age.
ALIVE_FILE = Path(tempfile.gettempdir()) / "maintenance-alive"
_BATCH = 100


class Maintenance:
    def __init__(
        self,
        settings: MaintenanceSettings,
        sessions: sessionmaker[Session],
        storage: ObjectStorage,
        queue: JobQueue,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._storage = storage
        self._queue = queue

    def recover(self) -> None:
        """Queue the jobs of dead workers again, and tell workers about every job that can start.

        The second part covers messages that Redis lost, and jobs whose retry delay has passed.
        """
        with self._sessions.begin() as session:
            queued, given_up = processing.recover_lost(session, self._settings.job_max_attempts)
            ready = processing.count_ready(session)
        for job_id in queued:
            metrics.JOBS_RECOVERED.inc()
            logger.warning("job_recovered", job_id=str(job_id))
        for job_id in given_up:
            metrics.JOBS_FINISHED.labels("failed").inc()
            logger.error("job_given_up", job_id=str(job_id))

        missing = ready - self._queue.waiting()
        if missing > 0:
            self._queue.announce(missing)
            logger.info("jobs_announced", count=missing)

    def clean_up(self) -> None:
        uploads = self._delete_expired(self._settings.upload_retention_hours, uploads_only=True)
        jobs = self._delete_expired(self._settings.result_retention_hours, uploads_only=False)
        orphans = self._delete_orphans()
        logger.info("files_cleaned_up", uploads=uploads, jobs=jobs, without_job=orphans)
        # Wakes a worker even when no job is waiting, so that it deletes what killed workers left on
        # its disk.
        self._queue.announce()

    def _delete_expired(self, hours: float, *, uploads_only: bool) -> int:
        deleted = 0
        while True:
            with self._sessions.begin() as session:
                expired = processing.find_expired(
                    session, hours=hours, uploads_only=uploads_only, limit=_BATCH
                )
            for job in expired:
                if uploads_only:
                    self._storage.delete(job.storage_key)
                else:
                    self._storage.delete_all(job_prefix(job.id))
            # Only after the files are gone, so that a failure leaves them to the next round.
            with self._sessions.begin() as session:
                processing.mark_deleted(
                    session, [job.id for job in expired], uploads_only=uploads_only
                )
            deleted += len(expired)
            if len(expired) < _BATCH:
                return deleted

    def _delete_orphans(self) -> int:
        """Uploads whose job was never stored, because the API stopped in between.

        Recent files are left alone: their job may be about to be stored.
        """
        before = datetime.now(UTC) - timedelta(hours=self._settings.upload_retention_hours)
        old = (
            (job_id, key)
            for key, modified in self._storage.list(JOBS_PREFIX)
            if modified < before and (job_id := job_id_of(key)) is not None
        )
        deleted = 0
        for batch in batched(old, 500):
            with self._sessions.begin() as session:
                existing = processing.existing_ids(session, {job_id for job_id, _ in batch})
            for job_id, key in batch:
                if job_id not in existing:
                    self._storage.delete(key)
                    deleted += 1
        return deleted


class QueueCollector(Collector):
    """The state of the queue, read from the database at each scrape."""

    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def collect(self) -> Iterator[Metric]:
        try:
            with self._sessions() as session:
                counts, oldest = processing.queue_state(session)
        except SQLAlchemyError as exc:
            # The other metrics are still served.
            logger.warning("queue_state_not_read", error_type=type(exc).__name__)
            return
        jobs = GaugeMetricFamily("ocr_jobs", "Jobs that have not ended.", labels=["status"])
        for status, count in counts.items():
            jobs.add_metric([status.lower()], count)
        yield jobs
        yield GaugeMetricFamily(
            "ocr_oldest_waiting_job_seconds",
            "How long the job that could start first has waited.",
            value=oldest,
        )


def _attempt(name: str, action: Callable[[], None]) -> None:
    """A failure must not stop the process: the next round tries again."""
    try:
        action()
    except (SQLAlchemyError, StorageError, QueueError) as exc:
        logger.warning("maintenance_failed", step=name, error_type=type(exc).__name__)


def main() -> None:
    settings = get_maintenance_settings()
    configure_logging(level=settings.log_level, service=f"{settings.service_name}-maintenance")
    sessions = sessionmaker(create_sync_engine(settings), expire_on_commit=False)
    maintenance = Maintenance(settings, sessions, ObjectStorage(settings), JobQueue(settings))
    metrics.serve_metrics(settings.metrics_port, [QueueCollector(sessions)])
    stop = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda *_: stop.set())

    logger.info("maintenance_started")
    next_clean_up = 0.0
    while not stop.is_set():
        _attempt("recover", maintenance.recover)
        if time.monotonic() >= next_clean_up:
            _attempt("clean_up", maintenance.clean_up)
            next_clean_up = time.monotonic() + settings.cleanup_interval_seconds
        ALIVE_FILE.touch()
        stop.wait(settings.recovery_interval_seconds)
    logger.info("maintenance_stopped")


if __name__ == "__main__":
    main()
