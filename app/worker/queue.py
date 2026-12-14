"""The Redis queue between the API and the workers.

A message only says that a job is waiting, not which one: the worker takes the next job from
PostgreSQL. A lost, repeated or outdated message can therefore never lose a job or run it twice.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from celery import Celery
from kombu.exceptions import OperationalError
from redis import Redis
from redis.exceptions import RedisError

from app.core.settings import Settings

PROCESS_TASK = "ocr.process_next_job"
_TIMEOUT_SECONDS = 3


class QueueError(Exception):
    """Redis did not take the message."""


@contextmanager
def _queue_errors() -> Iterator[None]:
    try:
        yield
    except (OperationalError, RedisError, OSError) as exc:
        raise QueueError(type(exc).__name__) from exc


class JobQueue:
    def __init__(self, settings: Settings) -> None:
        self._queue = settings.celery_queue
        timeouts = {
            "socket_connect_timeout": _TIMEOUT_SECONDS,
            "socket_timeout": _TIMEOUT_SECONDS,
        }
        self._celery = Celery("ocr-client", broker=settings.redis_url, set_as_current=False)
        self._celery.conf.update(
            task_default_queue=self._queue,
            broker_transport_options=timeouts,
            task_ignore_result=True,
        )
        self._redis = Redis.from_url(settings.redis_url, **timeouts)

    def announce(self, jobs: int = 1) -> None:
        # One retry, because a connection from before a Redis restart fails the first time.
        policy = {"max_retries": 1, "interval_start": 0}
        with _queue_errors():
            for _ in range(jobs):
                self._celery.send_task(PROCESS_TASK, retry=True, retry_policy=policy)

    def waiting(self) -> int:
        """Messages that no worker has taken yet."""
        with _queue_errors():
            return self._redis.llen(self._queue)

    def close(self) -> None:
        self._celery.close()
        self._redis.close()
