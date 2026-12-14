"""Simulated applications. They work against any running copy of the service:

OCR_API_KEY=... uv run --group load locust -f tests/load/locustfile.py --host URL ScanUser

The key's client needs high limits: create-client NAME --requests-per-minute 1000000
--max-queued-jobs 1000000

Besides the requests themselves, the report has three rows of type JOB: how long jobs waited in the
queue, how long they were processed, and the whole time from upload to result.
"""

import itertools
import os
import random
import time
import uuid
from datetime import datetime

import gevent
from locust import HttpUser, between, events, task

from tests.documents import marker, scanned_pdf, table
from tests.stack import JOBS

_POLL_SECONDS = 0.5
# Drawing pages takes the load generator's time, so documents are made once and used again.
_SCANS = {name: scanned_pdf(name, int(os.environ.get("SCAN_PAGES", "2"))) for name in "123456789"}
_numbers = itertools.count()


class _Application(HttpUser):
    """Submits a document, waits for it, downloads the result, and starts again after a pause."""

    abstract = True
    file_type: str

    def on_start(self) -> None:
        self.client.headers["X-API-Key"] = os.environ["OCR_API_KEY"]

    def document(self) -> tuple[bytes, str]:
        """A document, and a text that its result must contain."""
        raise NotImplementedError

    @task
    def process_document(self) -> None:
        data, expected = self.document()
        started = time.perf_counter()
        with self.client.post(
            JOBS,
            files={"file": (f"document.{self.file_type}", data)},
            data={"output_format": "text"},
            headers={"Idempotency-Key": uuid.uuid4().hex},
            name="submit",
            catch_response=True,
        ) as response:
            if response.status_code != 202:
                response.failure(f"status {response.status_code}")
                return
            job_id = response.json()["job_id"]

        while True:
            gevent.sleep(_POLL_SECONDS)
            with self.client.get(
                f"{JOBS}/{job_id}", name="status", catch_response=True
            ) as response:
                if response.status_code != 200:
                    response.failure(f"status {response.status_code}")
                    continue
                job = response.json()
            if job["status"] not in ("QUEUED", "PROCESSING"):
                break
        if job["status"] != "COMPLETED":
            self._record("upload to result", 0, RuntimeError(job["status"]))
            return
        with self.client.get(
            f"{JOBS}/{job_id}/result", name="result", catch_response=True
        ) as response:
            if response.status_code != 200 or expected not in response.text:
                response.failure("not the expected result")
                return
        submitted, begun = (
            datetime.fromisoformat(job[name]) for name in ("submitted_at", "started_at")
        )
        self._record("queue wait", (begun - submitted).total_seconds())
        self._record("processing", job["processing_seconds"])
        self._record("upload to result", time.perf_counter() - started)

    def _record(self, name: str, seconds: float, error: Exception | None = None) -> None:
        events.request.fire(
            request_type="JOB",
            name=name,
            response_time=seconds * 1000,
            response_length=0,
            exception=error,
            context={},
        )


class ScanUser(_Application):
    """Scanned pages: the OCR workers are the limit."""

    file_type = "pdf"
    wait_time = between(0, 1)

    def document(self) -> tuple[bytes, str]:
        name = random.choice(list(_SCANS))  # noqa: S311
        return _SCANS[name], marker(name, 1)


class TableUser(_Application):
    """Small CSV files, which need no OCR: the API, database and storage are the limit."""

    file_type = "csv"
    wait_time = between(0, 1)

    def document(self) -> tuple[bytes, str]:
        name = f"{os.getpid()}-{next(_numbers)}"
        return table(name), f"{name},49,"
