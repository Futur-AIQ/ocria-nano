"""The life of a job after submission, with real services and a stand-in for the OCR itself."""

import asyncio
import io
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, update
from sqlalchemy.orm import Session, sessionmaker

from app.api.resources import Resources
from app.core.settings import ApiSettings, MaintenanceSettings, WorkerSettings
from app.db import processing
from app.db.models import JobStatus, OcrJob, OutputFormat
from app.db.session import create_sync_engine
from app.main import create_app
from app.ocr.errors import DocumentError, EngineError
from app.ocr.processor import ProcessedDocument
from app.schemas.result import ResultWarning
from app.storage.s3 import StorageError
from app.worker.maintenance import Maintenance, QueueCollector
from app.worker.queue import QueueError
from app.worker.runner import JobRunner
from tests.conftest import SECRETS
from tests.integration.conftest import ROOT, URL, NewClient, environment, submit
from tests.samples import PDF

WARNING = ResultWarning(code="LITTLE_TEXT_FOUND", page_number=2, message="Almost no text.")


class FakeProcessor:
    def __init__(self, action: Callable[[], None] = lambda: None) -> None:
        self.action = action
        self.calls: list[tuple[bytes, str, str | None]] = []

    def process(self, source: Path, file_type: str, password: str | None) -> ProcessedDocument:
        self.calls.append((source.read_bytes(), file_type, password))
        self.action()
        outputs = {name: f"{name} result".encode() for name in OutputFormat}
        return ProcessedDocument(page_count=2, outputs=outputs, warnings=[WARNING])


@pytest.fixture
def sessions(services: ApiSettings) -> Iterator[sessionmaker[Session]]:
    engine = create_sync_engine(services)
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture(autouse=True)
def empty_queue(sessions: sessionmaker[Session], resources: Resources) -> None:
    """Workers take any client's jobs, so the ones other tests left behind must go."""
    with sessions.begin() as session:
        session.execute(
            update(OcrJob)
            .where(OcrJob.status.in_([JobStatus.QUEUED, JobStatus.PROCESSING]))
            .values(status=JobStatus.CANCELLED, completed_at=func.now())
        )
    resources.queue._redis.delete(resources.settings.celery_queue)


@pytest.fixture
def new_runner(
    sessions: sessionmaker[Session],
    resources: Resources,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., JobRunner]:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def create(processor: FakeProcessor, **overrides: object) -> JobRunner:
        values = {**SECRETS, "job_retry_delay_seconds": 0, **overrides}
        settings = WorkerSettings(_env_file=None, **values)
        return JobRunner(settings, sessions, resources.storage, processor)

    return create


@pytest.fixture
def maintenance(sessions: sessionmaker[Session], resources: Resources) -> Maintenance:
    settings = MaintenanceSettings(_env_file=None, **SECRETS)
    return Maintenance(settings, sessions, resources.storage, resources.queue)


def change(sessions: sessionmaker[Session], job_id: str, **values: object) -> None:
    with sessions.begin() as session:
        session.execute(update(OcrJob).where(OcrJob.id == uuid.UUID(job_id)).values(**values))


def load(sessions: sessionmaker[Session], job_id: str) -> OcrJob:
    with sessions() as session:
        job = session.get(OcrJob, uuid.UUID(job_id))
    assert job is not None
    return job


def files(resources: Resources, job_id: str) -> set[str]:
    return {key.split("/", 2)[2] for key, _ in resources.storage.list(f"jobs/{job_id}/")}


def ago(**interval: int) -> object:
    return func.now() - timedelta(**interval)


RESULT_NAMES = {"result.txt", "result.md", "result.json", "layout.json"}


# --- Workers ---


async def test_job_from_upload_to_result(
    client: httpx.AsyncClient,
    resources: Resources,
    sessions: sessionmaker[Session],
    new_runner: Callable[..., JobRunner],
    tmp_path: Path,
) -> None:
    body = (await submit(client, password="s3cret", output_format="markdown")).json()
    assert resources.queue.waiting() == 1

    processor = FakeProcessor()
    runner = new_runner(processor)
    assert runner.run_next() is True
    assert runner.run_next() is False
    assert processor.calls == [(PDF, "pdf", "s3cret")]

    details = (await client.get(body["status_url"])).json()
    assert details["status"] == "COMPLETED"
    assert details["file"]["page_count"] == 2
    assert details["warnings"] == [WARNING.model_dump()]
    assert details["processing_seconds"] >= 0
    assert details["started_at"] <= details["completed_at"]
    assert (await client.get(details["result_url"])).text == "markdown result"
    for name in OutputFormat:
        response = await client.get(details["result_url"], params={"format": name})
        assert response.text == f"{name} result"

    job = load(sessions, body["job_id"])
    assert (job.encrypted_password, job.lease_expires_at, job.attempts) == (None, None, 1)
    assert os.listdir(tmp_path) == []


async def test_document_at_fault_fails_at_once(
    client: httpx.AsyncClient, sessions: sessionmaker[Session], new_runner: Callable[..., JobRunner]
) -> None:
    def refuse() -> None:
        raise DocumentError("PASSWORD_INCORRECT", "The password is not correct.")

    body = (await submit(client, password="wrong")).json()
    runner = new_runner(FakeProcessor(refuse))
    assert runner.run_next()
    assert not runner.run_next()
    details = (await client.get(body["status_url"])).json()
    assert details["status"] == "FAILED"
    assert details["error"] == {
        "code": "PASSWORD_INCORRECT",
        "message": "The password is not correct.",
    }
    assert load(sessions, body["job_id"]).encrypted_password is None


@pytest.mark.parametrize("error", [EngineError("crashed"), StorageError("down"), ValueError("x")])
async def test_other_failures_are_tried_again_up_to_the_limit(
    client: httpx.AsyncClient, new_runner: Callable[..., JobRunner], error: Exception
) -> None:
    def fail() -> None:
        raise error

    body = (await submit(client)).json()
    processor = FakeProcessor(fail)
    runner = new_runner(processor)
    for _ in range(2):
        assert runner.run_next()
        assert (await client.get(body["status_url"])).json()["status"] == "QUEUED"
    assert runner.run_next()
    assert not runner.run_next()
    assert len(processor.calls) == 3
    details = (await client.get(body["status_url"])).json()
    assert (details["status"], details["error"]["code"]) == ("FAILED", "PROCESSING_FAILED")


async def test_temporary_failure_then_success(
    client: httpx.AsyncClient, sessions: sessionmaker[Session], new_runner: Callable[..., JobRunner]
) -> None:
    failures = [EngineError("crashed")]

    def fail_once() -> None:
        if failures:
            raise failures.pop()

    body = (await submit(client, password="s3cret")).json()
    runner = new_runner(FakeProcessor(fail_once), job_retry_delay_seconds=60)
    assert runner.run_next()
    assert not runner.run_next()  # it has to wait first
    change(sessions, body["job_id"], available_at=func.now())
    assert runner.run_next()
    assert (await client.get(body["status_url"])).json()["status"] == "COMPLETED"


async def test_unexpected_errors_are_logged_without_their_message(
    services: ApiSettings,
    client: httpx.AsyncClient,
    new_runner: Callable[..., JobRunner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail() -> None:
        raise ValueError("private document text")

    create_app(services)  # points logging at the captured output
    await submit(client, name="private-name.pdf")
    new_runner(FakeProcessor(fail)).run_next()
    out = capsys.readouterr().out
    assert '"error_type": "ValueError"' in out
    assert "test_processing.py" in out
    assert "private" not in out


async def test_each_job_runs_once_with_several_workers(
    client: httpx.AsyncClient, new_runner: Callable[..., JobRunner]
) -> None:
    for i in range(12):
        await submit(client, PDF + bytes([i]))
    processor = FakeProcessor(lambda: time.sleep(0.02))

    def work() -> None:
        runner = new_runner(processor)
        while runner.run_next():
            pass

    await asyncio.gather(*(asyncio.to_thread(work) for _ in range(4)))
    assert len(processor.calls) == 12
    assert len({data for data, _, _ in processor.calls}) == 12
    items = (await client.get(URL)).json()["items"]
    assert {item["status"] for item in items} == {"COMPLETED"}


async def test_cancelled_job_does_not_run(
    client: httpx.AsyncClient, new_runner: Callable[..., JobRunner]
) -> None:
    body = (await submit(client)).json()
    await client.delete(body["status_url"])
    assert not new_runner(FakeProcessor()).run_next()


async def test_oldest_job_runs_first(
    client: httpx.AsyncClient, new_runner: Callable[..., JobRunner]
) -> None:
    for i in range(3):
        await submit(client, PDF + bytes([i]))
    processor = FakeProcessor()
    runner = new_runner(processor)
    while runner.run_next():
        pass
    assert [data[-1] for data, _, _ in processor.calls] == [0, 1, 2]


async def test_clients_take_turns(
    new_client: NewClient, new_runner: Callable[..., JobRunner]
) -> None:
    busy, second, third = [await new_client() for _ in range(3)]
    for i in range(5):
        await submit(busy, PDF + b"busy" + bytes([i]))
    await submit(second, PDF + b"second0")
    await submit(second, PDF + b"second1")
    await submit(third, PDF + b"third0")
    processor = FakeProcessor()
    runner = new_runner(processor)
    while runner.run_next():
        pass
    order = [data.removeprefix(PDF)[:5].decode() for data, _, _ in processor.calls]
    # One job each, then the two that have more, and then what is left.
    assert order == [
        "busy\x00",
        "secon",
        "third",
        "busy\x01",
        "secon",
        *(f"busy{chr(i)}" for i in (2, 3, 4)),
    ]


async def test_clients_take_turns_with_jobs_still_running(
    new_client: NewClient, sessions: sessionmaker[Session]
) -> None:
    busy, other = await new_client(), await new_client()
    for _ in range(3):
        await submit(busy)
    with sessions.begin() as session:
        first = processing.claim_next(session, 60)
    expected = (await submit(other)).json()["job_id"]
    with sessions.begin() as session:
        second = processing.claim_next(session, 60)
    assert first is not None
    assert second is not None
    assert str(second.id) == expected


# --- Dead workers ---


async def test_job_of_a_dead_worker_runs_again(
    client: httpx.AsyncClient,
    resources: Resources,
    sessions: sessionmaker[Session],
    new_runner: Callable[..., JobRunner],
    maintenance: Maintenance,
) -> None:
    body = (await submit(client)).json()
    job_id = body["job_id"]
    started, go_on = threading.Event(), threading.Event()

    def stall() -> None:
        started.set()
        go_on.wait(10)

    stalled = asyncio.create_task(asyncio.to_thread(new_runner(FakeProcessor(stall)).run_next))
    await asyncio.to_thread(started.wait, 10)
    maintenance.recover()
    assert load(sessions, job_id).status == JobStatus.PROCESSING  # its lease is still valid

    change(sessions, job_id, lease_expires_at=ago(seconds=1))
    maintenance.recover()
    assert load(sessions, job_id).status == JobStatus.QUEUED
    assert new_runner(FakeProcessor()).run_next()
    assert load(sessions, job_id).attempts == 2

    # The first worker was only slow. What it does now must not change anything.
    go_on.set()
    await stalled
    job = load(sessions, job_id)
    assert (job.status, job.attempts) == (JobStatus.COMPLETED, 2)
    assert job.result_storage_key == f"jobs/{job_id}/result-2"
    assert files(resources, job_id) == {"input.pdf", *(f"result-2/{n}" for n in RESULT_NAMES)}


async def test_worker_that_lost_its_job_cannot_change_it(
    client: httpx.AsyncClient, sessions: sessionmaker[Session], maintenance: Maintenance
) -> None:
    body = (await submit(client)).json()
    with sessions.begin() as session:
        first = processing.claim_next(session, lease_seconds=-1)
    maintenance.recover()
    with sessions.begin() as session:
        second = processing.claim_next(session, lease_seconds=60)
    assert first is not None
    assert second is not None

    def finish(session: Session, job: OcrJob) -> bool:
        return processing.complete(
            session, job, result_storage_key="k", page_count=1, warnings=[], duration=1
        )

    with sessions.begin() as session:
        assert not processing.renew_lease(session, first, 60)
        assert not processing.fail(session, first, "CODE", "message", 1)
        assert not processing.retry_or_give_up(
            session, first, max_attempts=3, delay_seconds=0, duration=1
        )
        assert not finish(session, first)
    assert load(sessions, body["job_id"]).status == JobStatus.PROCESSING
    with sessions.begin() as session:
        assert finish(session, second)


async def test_job_that_kills_every_worker_is_given_up(
    client: httpx.AsyncClient,
    sessions: sessionmaker[Session],
    new_runner: Callable[..., JobRunner],
    maintenance: Maintenance,
) -> None:
    deadly = (await submit(client)).json()
    for attempt in range(1, 4):
        with sessions.begin() as session:
            job = processing.claim_next(session, lease_seconds=-1)  # and the worker dies
        assert job is not None
        assert job.attempts == attempt
        maintenance.recover()
    other = (await submit(client)).json()
    assert new_runner(FakeProcessor()).run_next()
    details = (await client.get(deadly["status_url"])).json()
    assert (details["status"], details["error"]["code"]) == ("FAILED", "PROCESSING_FAILED")
    assert (await client.get(other["status_url"])).json()["status"] == "COMPLETED"


async def test_lease_is_renewed_while_a_job_runs(
    client: httpx.AsyncClient,
    sessions: sessionmaker[Session],
    new_runner: Callable[..., JobRunner],
    maintenance: Maintenance,
) -> None:
    body = (await submit(client)).json()

    def outlast_the_lease() -> None:
        for _ in range(5):
            time.sleep(0.5)
            maintenance.recover()

    runner = new_runner(FakeProcessor(outlast_the_lease), job_lease_seconds=1)
    await asyncio.to_thread(runner.run_next)
    job = load(sessions, body["job_id"])
    assert (job.status, job.attempts) == (JobStatus.COMPLETED, 1)


# --- Lost messages ---


async def test_submission_succeeds_without_redis(
    client: httpx.AsyncClient,
    resources: Resources,
    maintenance: Maintenance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> None:
        raise QueueError("ConnectionError")

    with monkeypatch.context() as patch:
        patch.setattr(resources.queue, "announce", fail)
        assert (await submit(client)).status_code == 202
    assert resources.queue.waiting() == 0
    maintenance.recover()
    assert resources.queue.waiting() == 1
    maintenance.recover()  # nothing is missing any more
    assert resources.queue.waiting() == 1


def test_unreachable_redis_is_a_queue_error(settings: ApiSettings) -> None:
    queue = Resources.create(settings).queue
    for action in (queue.announce, queue.waiting):
        started = time.monotonic()
        with pytest.raises(QueueError):
            action()
        assert time.monotonic() - started < 8


# --- Clean-up ---


async def test_files_are_deleted_after_their_retention_period(
    client: httpx.AsyncClient,
    resources: Resources,
    sessions: sessionmaker[Session],
    new_runner: Callable[..., JobRunner],
    maintenance: Maintenance,
) -> None:
    urls = {}
    for age in ("fresh", "day", "week"):
        body = (await submit(client)).json()
        urls[age] = body
        assert new_runner(FakeProcessor()).run_next()
    waiting = (await submit(client)).json()
    change(sessions, waiting["job_id"], created_at=ago(days=30))
    change(sessions, urls["day"]["job_id"], completed_at=ago(hours=25))
    change(sessions, urls["week"]["job_id"], completed_at=ago(days=7, hours=1))

    for _ in range(2):  # repeating it changes nothing
        maintenance.clean_up()
        results = {f"result-1/{name}" for name in RESULT_NAMES}
        assert files(resources, urls["fresh"]["job_id"]) == {"input.pdf", *results}
        assert files(resources, urls["day"]["job_id"]) == results
        assert files(resources, urls["week"]["job_id"]) == set()
        assert files(resources, waiting["job_id"]) == {"input.pdf"}

    statuses = [
        (await client.get(f"{urls[age]['status_url']}/result")).status_code
        for age in ("fresh", "day", "week")
    ]
    assert statuses == [200, 200, 410]
    assert (await client.get(urls["week"]["status_url"])).json()["status"] == "COMPLETED"


async def test_failed_deletion_is_repeated_next_time(
    client: httpx.AsyncClient,
    resources: Resources,
    sessions: sessionmaker[Session],
    maintenance: Maintenance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = (await submit(client)).json()
    change(sessions, body["job_id"], status=JobStatus.FAILED, completed_at=ago(days=2))

    def fail(_key: str) -> None:
        raise StorageError("down")

    with monkeypatch.context() as patch:
        patch.setattr(resources.storage, "delete", fail)
        with pytest.raises(StorageError):
            maintenance.clean_up()
    assert files(resources, body["job_id"]) == {"input.pdf"}
    maintenance.clean_up()
    assert files(resources, body["job_id"]) == set()


def test_idle_worker_deletes_what_a_killed_one_left(
    resources: Resources,
    new_runner: Callable[..., JobRunner],
    maintenance: Maintenance,
    tmp_path: Path,
) -> None:
    for name, age in (("ocr-job-old", 10_000), ("ocr-old", 10_000), ("ocr-job-new", 60)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "input.pdf").write_bytes(PDF)
        os.utime(tmp_path / name, (time.time() - age,) * 2)
    maintenance.clean_up()
    assert resources.queue.waiting() == 1
    assert not new_runner(FakeProcessor()).run_next()
    assert os.listdir(tmp_path) == ["ocr-job-new"]


async def test_uploads_without_a_job_are_deleted(
    client: httpx.AsyncClient, resources: Resources, sessions: sessionmaker[Session]
) -> None:
    kept = (await submit(client)).json()["job_id"]
    orphan = str(uuid.uuid4())
    resources.storage.put(f"jobs/{orphan}/input.pdf", io.BytesIO(PDF), "x/y")
    resources.storage.put("jobs/unknown/file", io.BytesIO(PDF), "x/y")

    def clean_up(hours: float) -> None:
        settings = MaintenanceSettings(_env_file=None, **SECRETS, upload_retention_hours=hours)
        Maintenance(settings, sessions, resources.storage, resources.queue).clean_up()

    clean_up(24)
    assert files(resources, orphan) == {"input.pdf"}  # its job may be about to be stored
    await asyncio.sleep(2)
    clean_up(1 / 3600)
    assert files(resources, orphan) == set()
    assert files(resources, kept) == {"input.pdf"}
    assert files(resources, "unknown") == {"file"}  # not ours to delete


# --- The real processes ---


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def scrape(port: int) -> dict[str, float]:
    async with httpx.AsyncClient() as http:
        text = (await http.get(f"http://127.0.0.1:{port}/metrics")).text
    samples = (line.rsplit(" ", 1) for line in text.splitlines() if not line.startswith("#"))
    return {name: float(value) for name, value in samples}


WORKER_METRICS, MAINTENANCE_METRICS = _free_port(), _free_port()


@pytest.fixture
def processes(services: ApiSettings, tmp_path: Path) -> Iterator[list[subprocess.Popen]]:
    """A Celery worker and the maintenance process. CSV files need neither LibreOffice nor OCR."""
    variables = {
        **environment(services),
        "OCR_BACKEND": "tesseract",
        "RECOVERY_INTERVAL_SECONDS": "0.5",
        "TMPDIR": str(tmp_path),
    }
    own_variables = (
        {"METRICS_PORT": str(WORKER_METRICS), "PROMETHEUS_MULTIPROC_DIR": str(tmp_path / "m")},
        {"METRICS_PORT": str(MAINTENANCE_METRICS)},
    )
    commands = (
        ["celery", "-A", "app.worker.celery_app", "--quiet", "worker", "--concurrency=2"],
        ["app.worker.maintenance"],
    )
    with (tmp_path / "log").open("wb") as log:
        started = [
            subprocess.Popen(  # noqa: S603
                [sys.executable, "-m", *command],
                cwd=ROOT,
                env={**variables, **own},
                stdout=log,
                stderr=log,
            )
            for command, own in zip(commands, own_variables, strict=True)
        ]
    yield started
    for process in started:
        process.send_signal(signal.SIGTERM)
    codes = [process.wait(30) for process in started]
    assert codes == [0, 0], (tmp_path / "log").read_text()


async def test_real_worker(
    client: httpx.AsyncClient, processes: list[subprocess.Popen], tmp_path: Path
) -> None:
    bodies = [(await submit(client, f"a,b\n{i},2\n".encode(), "t.csv")).json() for i in range(5)]
    deadline = time.monotonic() + 40
    pending = {body["status_url"] for body in bodies}
    while pending and time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        pending = {
            url for url in pending if (await client.get(url)).json()["status"] != "COMPLETED"
        }
    assert not pending, (tmp_path / "log").read_text()
    texts = [
        (await client.get(f"{b['status_url']}/result", params={"format": "text"})).text
        for b in bodies
    ]
    assert texts == [f"a,b\n{i},2\n" for i in range(5)]

    await submit(client, b"\n\n", "empty.csv")
    for _ in range(50):
        numbers = await scrape(WORKER_METRICS)
        if numbers['ocr_jobs_finished_total{outcome="failed"}']:
            break
        await asyncio.sleep(0.2)
    # Two processes did the work; together their numbers match the jobs.
    assert numbers['ocr_jobs_finished_total{outcome="completed"}'] == 5
    assert numbers['ocr_jobs_finished_total{outcome="failed"}'] == 1
    assert numbers["ocr_pages_processed_total"] == 5
    assert numbers["ocr_job_duration_seconds_count"] == 5
    assert numbers["ocr_job_queue_wait_seconds_count"] == 6
    queue = await scrape(MAINTENANCE_METRICS)
    assert (queue['ocr_jobs{status="queued"}'], queue['ocr_jobs{status="processing"}']) == (0, 0)


async def test_queue_metrics(
    client: httpx.AsyncClient, sessions: sessionmaker[Session], settings: ApiSettings
) -> None:
    first = (await submit(client)).json()
    await submit(client)
    with sessions.begin() as session:
        processing.claim_next(session, 60)
    await submit(client)
    change(sessions, first["job_id"], available_at=ago(days=1))  # running, so it does not count
    with sessions.begin() as session:
        session.execute(
            update(OcrJob)
            .where(OcrJob.status == JobStatus.QUEUED)
            .values(available_at=ago(seconds=90))
        )

    def samples(collector: QueueCollector) -> dict[tuple[str, ...], float]:
        return {
            (sample.name, *sample.labels.values()): sample.value
            for metric in collector.collect()
            for sample in metric.samples
        }

    values = samples(QueueCollector(sessions))
    assert values[("ocr_jobs", "queued")] == 2
    assert values[("ocr_jobs", "processing")] == 1
    assert 90 <= values[("ocr_oldest_waiting_job_seconds",)] < 120
    # Without a database, the other metrics must still be served.
    assert samples(QueueCollector(sessionmaker(create_sync_engine(settings)))) == {}
