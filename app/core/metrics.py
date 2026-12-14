"""Prometheus metrics. Each container serves its own on an internal port, at `/metrics`."""

import os
from collections.abc import Iterable, Iterator
from http.server import HTTPServer
from pathlib import Path

# A Celery worker is several processes. With this variable set, they share their numbers through
# files in that directory, which must exist before prometheus_client is imported.
_SHARED_DIR = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
if _SHARED_DIR:
    Path(_SHARED_DIR).mkdir(parents=True, exist_ok=True)

from prometheus_client import (  # noqa: E402
    REGISTRY,
    CollectorRegistry,
    Counter,
    Histogram,
    start_http_server,
)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric  # noqa: E402
from prometheus_client.multiprocess import MultiProcessCollector  # noqa: E402
from prometheus_client.registry import Collector  # noqa: E402

HTTP_REQUESTS = Histogram(
    "ocr_http_request_duration_seconds",
    "API requests. An upload counts from its first byte to the response.",
    ["method", "route", "status"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)
JOBS_SUBMITTED = Counter("ocr_jobs_submitted", "Accepted jobs.", ["file_type"])
JOBS_FINISHED = Counter("ocr_jobs_finished", "Jobs that ended.", ["outcome"])
ATTEMPTS_FAILED = Counter(
    "ocr_job_attempts_failed", "Attempts that ended in a temporary failure.", ["reason"]
)
JOBS_RECOVERED = Counter("ocr_jobs_recovered", "Jobs queued again because their worker died.")
PAGES_PROCESSED = Counter("ocr_pages_processed", "Pages of completed jobs.")
QUEUE_WAIT = Histogram(
    "ocr_job_queue_wait_seconds",
    "Time between the moment a job could start and its start.",
    buckets=(0.1, 0.5, 1, 5, 15, 30, 60, 300, 900, 3600),
)
JOB_DURATION = Histogram(
    "ocr_job_duration_seconds",
    "Processing time of completed jobs, from download to stored result.",
    buckets=(0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 900),
)
for _outcome in ("completed", "failed", "cancelled"):
    JOBS_FINISHED.labels(_outcome)  # so that the series exist, as 0, from the start

_CGROUP = Path("/sys/fs/cgroup")


class ContainerCollector(Collector):
    """Memory and processor time of the whole container, LibreOffice and OCR processes included."""

    def collect(self) -> Iterator[Metric]:
        try:
            memory = _read_values(_CGROUP / "memory.stat")
            used = int((_CGROUP / "memory.current").read_text()) - memory["inactive_file"]
            processor = _read_values(_CGROUP / "cpu.stat")["usage_usec"] / 1_000_000
        except (OSError, KeyError, ValueError):
            return  # not in a container, or one without cgroup v2
        yield GaugeMetricFamily(
            "ocr_container_memory_bytes", "Memory in use, without reclaimable cache.", value=used
        )
        yield CounterMetricFamily(
            "ocr_container_cpu_seconds", "Processor time used.", value=processor
        )


def _read_values(path: Path) -> dict[str, int]:
    return {name: int(value) for name, value in map(str.split, path.read_text().splitlines())}


def serve_metrics(port: int | None, collectors: Iterable[Collector] = ()) -> HTTPServer | None:
    """Serve this container's metrics in a background thread, unless `port` is None."""
    if port is None:
        return None
    registry = CollectorRegistry()
    if _SHARED_DIR:
        MultiProcessCollector(registry)
    else:
        registry.register(REGISTRY)  # type: ignore[arg-type]
    for collector in (ContainerCollector(), *collectors):
        registry.register(collector)
    server, _thread = start_http_server(port, registry=registry)
    return server
