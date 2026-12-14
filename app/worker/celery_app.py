"""Celery application: `celery -A app.worker.celery_app worker`."""

import os
from functools import lru_cache
from typing import Any

from celery import Celery
from celery.signals import (
    setup_logging,
    worker_init,
    worker_process_init,
    worker_process_shutdown,
    worker_ready,
)
from sqlalchemy.orm import sessionmaker

from app.core.logging import configure_logging
from app.core.metrics import serve_metrics
from app.core.settings import get_worker_settings
from app.db.session import create_sync_engine
from app.ocr.engine import require_backend
from app.ocr.processor import DocumentProcessor
from app.storage.s3 import ObjectStorage
from app.worker.limits import limit_process
from app.worker.queue import PROCESS_TASK
from app.worker.runner import JobRunner

settings = get_worker_settings()

celery_app = Celery("ocr", broker=settings.redis_url)
celery_app.conf.update(
    task_default_queue=settings.celery_queue,
    accept_content=["json"],
    task_serializer="json",
    # Results live in PostgreSQL and object storage, not in Celery.
    task_ignore_result=True,
    # With these two, a worker process holds one message: the one it is working on. The rest stay in
    # Redis for whichever worker is free.
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    timezone="UTC",
)


@lru_cache
def _processor() -> DocumentProcessor:
    return DocumentProcessor(settings)


@lru_cache
def _runner() -> JobRunner:
    """One for each worker process, created after Celery has started it."""
    sessions = sessionmaker(create_sync_engine(settings), expire_on_commit=False)
    return JobRunner(settings, sessions, ObjectStorage(settings), _processor())


@celery_app.task(name=PROCESS_TASK, time_limit=settings.job_time_limit_seconds)
def process_next_job() -> None:
    _runner().run_next()


@setup_logging.connect
def _configure_worker_logging(**_: Any) -> None:
    configure_logging(level=settings.log_level, service=f"{settings.service_name}-worker")


@worker_init.connect
def _check_backend(**_: Any) -> None:
    # Otherwise a worker without the model would take every job and let it fail.
    require_backend(settings.ocr_backend)


@worker_ready.connect
def _serve_metrics(**_: Any) -> None:
    serve_metrics(settings.metrics_port)


@worker_process_init.connect
def _prepare_process(**_: Any) -> None:
    limit_process(settings.process_memory_bytes)
    # LiteParse's process inherits it, and a crash there can print parts of the document. Our own
    # logs go to standard output.
    with open(os.devnull, "wb") as nowhere:
        os.dup2(nowhere.fileno(), 2)


@worker_process_shutdown.connect
def _stop_ocr(**_: Any) -> None:
    if _processor.cache_info().currsize:
        _processor().close()
