import asyncio
import io
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from prometheus_client import REGISTRY, generate_latest
from sqlalchemy import select, update

from app.api.resources import Resources
from app.core.rate_limit import enforce_rate_limit
from app.core.security import generate_api_key
from app.core.settings import ApiSettings
from app.db.models import ApiClient, ApiKey, JobStatus, OcrJob, OutputFormat
from app.main import create_app
from app.ocr.results import RESULT_FILES, result_key
from app.storage.s3 import StorageError
from tests.integration.conftest import ROOT, URL, NewClient, environment, submit
from tests.samples import DOCX, PDF


async def set_job(resources: Resources, job_id: str, **values: object) -> None:
    async with resources.session_factory.begin() as session:
        await session.execute(update(OcrJob).where(OcrJob.id == uuid.UUID(job_id)).values(**values))


async def load_job(resources: Resources, job_id: str) -> OcrJob:
    async with resources.session_factory() as session:
        job = await session.get(OcrJob, uuid.UUID(job_id))
    assert job is not None
    return job


def stored_keys(resources: Resources) -> set[str]:
    listing = resources.storage._client.list_objects_v2(Bucket=resources.storage.bucket)
    return {item["Key"] for item in listing.get("Contents", [])}


def code(response: httpx.Response) -> str:
    return response.json()["error"]["code"]


# --- Submission ---


async def test_submit_stores_the_file_and_the_job(
    client: httpx.AsyncClient, resources: Resources
) -> None:
    response = await submit(
        client, name="../My report.PDF", output_format="markdown", password="s3cret"
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == {"job_id", "status", "submitted_at", "status_url"}
    assert body["status"] == "QUEUED"
    assert response.headers["Location"] == body["status_url"] == f"{URL}/{body['job_id']}"

    job = await load_job(resources, body["job_id"])
    assert (job.original_filename, job.file_type, job.file_size) == (
        "My report.PDF",
        "pdf",
        len(PDF),
    )
    assert b"".join(resources.storage.open(job.storage_key).chunks()) == PDF
    assert job.encrypted_password
    assert "s3cret" not in job.encrypted_password
    assert resources.password_cipher.decrypt(job.encrypted_password) == "s3cret"

    details = (await client.get(body["status_url"])).json()
    assert details["file"] == {
        "name": "My report.PDF",
        "type": "pdf",
        "size_bytes": len(PDF),
        "page_count": None,
    }
    assert (details["output_format"], details["result_url"]) == ("markdown", None)
    assert "password" not in str(details)


@pytest.mark.parametrize(
    ("change", "status", "expected"),
    [
        ({"name": "a.exe"}, 415, "UNSUPPORTED_FILE_TYPE"),
        ({"data": b"not a pdf"}, 415, "FILE_CONTENT_MISMATCH"),
        ({"data": b""}, 422, "EMPTY_FILE"),
        ({"data": PDF + b"x" * 200_000}, 413, "FILE_TOO_LARGE"),
        ({"data": PDF + b"x" * 400_000}, 413, "FILE_TOO_LARGE"),
        ({"output_format": "html"}, 422, "VALIDATION_ERROR"),
        ({"language": "fr"}, 422, "VALIDATION_ERROR"),
        ({"unknown": "1"}, 422, "VALIDATION_ERROR"),
        ({"data": DOCX, "name": "a.docx", "password": "x"}, 422, "VALIDATION_ERROR"),
        ({"password": "x" * 128}, 422, "VALIDATION_ERROR"),
        ({"key": "has space"}, 422, "VALIDATION_ERROR"),
    ],
)
async def test_invalid_submissions_store_nothing(
    client: httpx.AsyncClient,
    resources: Resources,
    change: dict,
    status: int,
    expected: str,
) -> None:
    before = stored_keys(resources)
    response = await submit(client, **change)
    assert (response.status_code, code(response)) == (status, expected), response.text
    assert (await client.get(URL)).json()["items"] == []
    assert stored_keys(resources) == before


async def test_missing_file_and_wrong_body_type(client: httpx.AsyncClient) -> None:
    for request in ({"data": {"output_format": "text"}}, {"json": {"file": "x"}}, {}):
        response = await client.post(URL, **request)
        assert (response.status_code, code(response)) == (422, "VALIDATION_ERROR")


async def _endless_upload(sent: list[int]) -> AsyncIterator[bytes]:
    yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n\r\n' + PDF
    for _ in range(1000):
        sent.append(10_000)
        yield b"x" * 10_000
    yield b"\r\n--b--\r\n"


MULTIPART = {"Content-Type": "multipart/form-data; boundary=b"}


async def test_upload_without_declared_length_stops_at_the_limit(client: httpx.AsyncClient) -> None:
    sent: list[int] = []
    response = await client.post(URL, content=_endless_upload(sent), headers=MULTIPART)
    assert (response.status_code, code(response)) == (413, "FILE_TOO_LARGE")
    assert sum(sent) < 400_000


async def test_body_is_not_read_without_a_valid_key(app: FastAPI) -> None:
    sent: list[int] = []
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as anonymous:
        response = await anonymous.post(URL, content=_endless_upload(sent), headers=MULTIPART)
    assert (response.status_code, code(response)) == (401, "UNAUTHORIZED")
    assert sent == []


async def test_storage_failure_creates_no_job(
    client: httpx.AsyncClient, resources: Resources, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> None:
        raise StorageError("down")

    monkeypatch.setattr(resources.storage, "put", fail)
    response = await submit(client)
    assert (response.status_code, code(response)) == (503, "SERVICE_UNAVAILABLE")
    assert response.headers["Retry-After"]
    assert (await client.get(URL)).json()["items"] == []


# --- Idempotency ---


async def test_repeated_submission_returns_the_original_job(client: httpx.AsyncClient) -> None:
    first = await submit(client, key="order-1")
    again = await submit(client, key="order-1", name="renamed.pdf")
    assert (first.status_code, again.status_code) == (202, 200)
    assert first.json() == again.json()
    for change in ({"data": PDF + b"2"}, {"output_format": "text"}):
        reused = await submit(client, key="order-1", **change)
        assert (reused.status_code, code(reused)) == (409, "IDEMPOTENCY_KEY_REUSED")
    assert len((await client.get(URL)).json()["items"]) == 1


async def test_idempotency_keys_are_separate_per_client(new_client: NewClient) -> None:
    one, two = await new_client(), await new_client()
    first, second = await submit(one, key="same"), await submit(two, key="same")
    assert (first.status_code, second.status_code) == (202, 202)
    assert first.json()["job_id"] != second.json()["job_id"]


async def test_simultaneous_duplicates_create_one_job(
    client: httpx.AsyncClient, resources: Resources
) -> None:
    before = stored_keys(resources)
    responses = await asyncio.gather(*(submit(client, key="race") for _ in range(10)))
    assert sorted(r.status_code for r in responses) == [200] * 9 + [202]
    assert len({r.json()["job_id"] for r in responses}) == 1
    assert len(stored_keys(resources) - before) == 1  # the losers' uploads were deleted


# --- Limits ---


async def test_ten_simultaneous_submissions_are_accepted(new_client: NewClient) -> None:
    client = await new_client()  # with the default limits
    responses = await asyncio.gather(*(submit(client, PDF + bytes([i])) for i in range(10)))
    assert [r.status_code for r in responses] == [202] * 10
    assert len({r.json()["job_id"] for r in responses}) == 10


async def test_queue_limit_holds_under_simultaneous_submissions(
    new_client: NewClient, resources: Resources
) -> None:
    client = await new_client(max_queued_jobs=3)
    before = stored_keys(resources)
    responses = await asyncio.gather(*(submit(client) for _ in range(10)))
    assert sorted(r.status_code for r in responses) == [202] * 3 + [429] * 7
    refused = next(r for r in responses if r.status_code == 429)
    assert code(refused) == "TOO_MANY_QUEUED_JOBS"
    assert refused.headers["Retry-After"]
    assert len(stored_keys(resources) - before) == 3

    accepted = next(r for r in responses if r.status_code == 202)
    assert (await client.delete(accepted.json()["status_url"])).status_code == 200
    assert (await submit(client)).status_code == 202


async def test_total_queue_limit(
    client: httpx.AsyncClient, resources: Resources, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resources.settings, "max_queued_jobs_total", 1)
    await submit(client)
    response = await submit(client)
    assert (response.status_code, code(response)) == (503, "QUEUE_FULL")


async def test_rate_limit_is_per_client(
    new_client: NewClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 50 seconds into a minute
    monkeypatch.setattr("app.core.rate_limit.time.time", lambda: 1_000_000_010)
    limited, other = await new_client(requests_per_minute=3), await new_client()
    statuses = [(await limited.get(URL)).status_code for _ in range(4)]
    assert statuses == [200, 200, 200, 429]
    refused = await limited.get(URL)
    assert code(refused) == "RATE_LIMIT_EXCEEDED"
    assert refused.headers["Retry-After"] == "10"
    assert (await other.get(URL)).status_code == 200
    monkeypatch.setattr("app.core.rate_limit.time.time", lambda: 1_000_000_020)  # the next minute
    assert (await limited.get(URL)).status_code == 200


async def test_rate_limit_lets_requests_through_without_redis(settings: ApiSettings) -> None:
    unreachable = Resources.create(settings)
    await enforce_rate_limit(unreachable.redis, "client", 0)
    await unreachable.close()


# --- Authentication and isolation ---


async def test_rejected_keys_all_look_the_same(
    app: FastAPI, resources: Resources, new_client: NewClient
) -> None:
    async def key_after(change: object) -> str:
        http = await new_client()
        value = http.headers["X-API-Key"]
        async with resources.session_factory.begin() as session:
            key = await session.scalar(select(ApiKey).where(ApiKey.prefix == value[4:16]))
            assert key is not None
            if change == "inactive":
                await session.execute(
                    update(ApiClient).where(ApiClient.id == key.client_id).values(is_active=False)
                )
            elif isinstance(change, dict):
                for name, new_value in change.items():
                    setattr(key, name, new_value)
        return value

    now = datetime.now(UTC)
    valid = await key_after({"expires_at": now + timedelta(hours=1)})
    rejected = [
        None,
        "",
        "wrong",
        valid[:-1] + ("0" if valid[-1] != "0" else "1"),  # right prefix, wrong secret
        generate_api_key(resources.settings.api_key_pepper).value,  # never registered
        await key_after({"revoked_at": now}),
        await key_after({"expires_at": now - timedelta(seconds=1)}),
        await key_after("inactive"),
    ]
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        assert (await http.get(URL, headers={"X-API-Key": valid})).status_code == 200
        for value in rejected:
            headers = {} if value is None else {"X-API-Key": value}
            response = await http.get(URL, headers=headers)
            error = {k: v for k, v in response.json()["error"].items() if k != "request_id"}
            assert (response.status_code, error) == (
                401,
                {"code": "UNAUTHORIZED", "message": "A valid X-API-Key header is required."},
            )


async def test_other_clients_jobs_look_missing(
    client: httpx.AsyncClient, new_client: NewClient, resources: Resources
) -> None:
    url = (await submit(client)).json()["status_url"]
    stranger = await new_client()
    for response in (
        await stranger.get(url),
        await stranger.get(f"{url}/result"),
        await stranger.delete(url),
    ):
        assert (response.status_code, code(response)) == (404, "JOB_NOT_FOUND")
    assert (await stranger.get(URL)).json()["items"] == []
    assert (await client.get(url)).json()["status"] == "QUEUED"


# --- Listing ---


async def test_list_pages_through_every_job_once(
    client: httpx.AsyncClient, resources: Resources
) -> None:
    ids = [(await submit(client)).json()["job_id"] for _ in range(5)]
    # Jobs created at the same instant must not be skipped or repeated between pages.
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    for job_id in ids[1:4]:
        await set_job(resources, job_id, created_at=instant)

    seen, cursor, pages = [], None, 0
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        body = (await client.get(URL, params=params)).json()
        seen += [item["job_id"] for item in body["items"]]
        pages += 1
        if not (cursor := body["next_cursor"]):
            break
    assert pages == 3
    assert len(seen) == 5
    assert set(seen) == set(ids)
    assert seen[:2] == [ids[4], ids[0]]  # newest first


async def test_list_filters_by_status(client: httpx.AsyncClient, resources: Resources) -> None:
    ids = [(await submit(client)).json()["job_id"] for _ in range(2)]
    await set_job(resources, ids[0], status=JobStatus.PROCESSING)
    items = (await client.get(URL, params={"status": "PROCESSING"})).json()["items"]
    assert [item["job_id"] for item in items] == [ids[0]]


@pytest.mark.parametrize(
    "params",
    [{"status": "NOPE"}, {"limit": 0}, {"limit": 101}, {"cursor": "%%%"}, {"cursor": "bm9wZQ=="}],
)
async def test_list_rejects_invalid_parameters(client: httpx.AsyncClient, params: dict) -> None:
    assert (await client.get(URL, params=params)).status_code == 422


# --- Result ---


async def test_result_of_a_completed_job_in_every_format(
    client: httpx.AsyncClient, resources: Resources
) -> None:
    body = (await submit(client, output_format="markdown")).json()
    prefix = f"jobs/{body['job_id']}/result"
    for output_format in OutputFormat:
        content = f"content of {output_format} é".encode()
        resources.storage.put(result_key(prefix, output_format), io.BytesIO(content), "x/y")
    await set_job(resources, body["job_id"], status=JobStatus.COMPLETED, result_storage_key=prefix)
    result_url = (await client.get(body["status_url"])).json()["result_url"]

    default = await client.get(result_url)
    assert (default.status_code, default.text) == (200, "content of markdown é")
    assert default.headers["X-Content-Type-Options"] == "nosniff"
    for output_format in OutputFormat:
        response = await client.get(result_url, params={"format": output_format})
        assert response.text == f"content of {output_format} é"
        assert response.headers["Content-Type"] == RESULT_FILES[output_format].media_type

    await set_job(resources, body["job_id"], files_deleted_at=datetime.now(UTC))
    expired = await client.get(result_url)
    assert (expired.status_code, code(expired)) == (410, "RESULT_EXPIRED")
    assert (await client.get(body["status_url"])).json()["result_url"] is None


async def test_result_before_completion(client: httpx.AsyncClient, resources: Resources) -> None:
    body = (await submit(client)).json()
    url = f"{body['status_url']}/result"
    for status in (JobStatus.QUEUED, JobStatus.PROCESSING):
        await set_job(resources, body["job_id"], status=status)
        response = await client.get(url)
        assert (response.status_code, response.json()["status"]) == (202, status)

    await set_job(
        resources,
        body["job_id"],
        status=JobStatus.FAILED,
        error_code="CORRUPT_DOCUMENT",
        error_message="The document is damaged.",
    )
    failed = await client.get(url)
    assert (failed.status_code, code(failed)) == (409, "JOB_FAILED")
    assert failed.json()["error"]["details"] == {"job_error_code": "CORRUPT_DOCUMENT"}
    details = (await client.get(body["status_url"])).json()
    assert details["error"] == {"code": "CORRUPT_DOCUMENT", "message": "The document is damaged."}


# --- Cancellation ---


async def test_cancel_removes_the_file_and_password(
    client: httpx.AsyncClient, resources: Resources
) -> None:
    body = (await submit(client, password="s3cret")).json()
    for _ in range(2):  # repeating a cancellation is harmless
        response = await client.delete(body["status_url"])
        assert (response.status_code, response.json()["status"]) == (200, "CANCELLED")
    job = await load_job(resources, body["job_id"])
    assert job.encrypted_password is None
    assert job.completed_at is not None
    with pytest.raises(StorageError):
        resources.storage.open(job.storage_key)
    result = await client.get(f"{body['status_url']}/result")
    assert (result.status_code, code(result)) == (409, "JOB_CANCELLED")


@pytest.mark.parametrize("status", [JobStatus.PROCESSING, JobStatus.COMPLETED, JobStatus.FAILED])
async def test_started_jobs_cannot_be_cancelled(
    client: httpx.AsyncClient, resources: Resources, status: JobStatus
) -> None:
    body = (await submit(client)).json()
    await set_job(resources, body["job_id"], status=status)
    response = await client.delete(body["status_url"])
    assert (response.status_code, code(response)) == (409, "JOB_NOT_CANCELLABLE")
    assert (await load_job(resources, body["job_id"])).status == status


# --- Logs, documentation and operator commands ---


async def test_logs_contain_no_private_values(
    services: ApiSettings, client: httpx.AsyncClient, capsys: pytest.CaptureFixture[str]
) -> None:
    create_app(services)  # points logging at the captured output
    marker = b"private-document-text"
    await submit(client, PDF + marker, name="private-name.pdf", password="private-password")
    await submit(client, b"private-document-text", name="private-name.pdf")
    out = capsys.readouterr().out
    assert "job_submitted" in out
    assert "client_id" in out
    for value in ("private-", client.headers["X-API-Key"]):
        assert value not in out


async def test_openapi_describes_the_upload(app: FastAPI) -> None:
    submit_operation = app.openapi()["paths"][URL]["post"]
    schema = submit_operation["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert set(schema["properties"]) == {"file", "output_format", "language", "password"}
    assert submit_operation["security"] == [{"APIKeyHeader": []}]


async def test_operator_commands(services: ApiSettings, app: FastAPI, resources: Resources) -> None:
    def cli(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [sys.executable, "-m", "app.cli", *arguments],
            cwd=ROOT,
            env=environment(services),
            capture_output=True,
            text=True,
        )

    async def status(key: str) -> int:
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            return (await http.get(URL, headers={"X-API-Key": key})).status_code

    assert cli("create-key", "cli-app").returncode == 1  # no such client yet
    assert cli("create-client", "cli-app", "--max-queued-jobs", "7").returncode == 0
    assert cli("create-client", "cli-app").returncode == 1
    key = cli("create-key", "cli-app", "--expires-in-days", "30").stdout.strip()
    assert await status(key) == 200

    prefix = key[4:16]
    listing = cli("list-keys").stdout
    assert f"cli-app\t{prefix}\tactive until" in listing
    assert key not in listing
    assert cli("revoke-key", prefix).returncode == 0
    assert await status(key) == 401
    assert f"cli-app\t{prefix}\trevoked" in cli("list-keys").stdout
    async with resources.session_factory() as session:
        stored = await session.scalar(select(ApiKey.key_hash).where(ApiKey.prefix == prefix))
    assert stored not in (None, key)


# --- Metrics and hostile requests ---


async def test_request_metrics_name_routes_and_not_what_callers_sent(
    client: httpx.AsyncClient,
) -> None:
    def count(method: str, route: str, status: str) -> float:
        labels = {"method": method, "route": route, "status": status}
        return REGISTRY.get_sample_value("ocr_http_request_duration_seconds_count", labels) or 0

    route = "/api/v1/ocr/jobs/{job_id}"
    before = count("GET", route, "404"), count("other", "unmatched", "404")
    for _ in range(3):
        await client.get(f"{URL}/{uuid.uuid4()}")
        await client.request("SECRETMETHOD", "/secret-path")
    assert count("GET", route, "404") - before[0] == 3
    assert count("other", "unmatched", "404") - before[1] == 3
    assert "secret" not in generate_latest().decode().lower()


async def test_metrics_are_not_on_the_public_port(client: httpx.AsyncClient) -> None:
    assert (await client.get("/metrics")).status_code == 404


def _part(name: str, value: bytes = b"x", extra: str = "") -> bytes:
    head = f'--b\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n\r\n'
    return head.encode() + value + b"\r\n"


@pytest.mark.parametrize(
    "body",
    [
        b"".join(_part(f"f{i}") for i in range(50_000)),
        b"".join(_part("file", PDF, f'; filename="{i}.pdf"') for i in range(1000)),
        _part("output_format", b"x" * 1_000_000),
        _part("x" * 1_000_000),
        b"--b\r\n" + b"A: b\r\n" * 50_000 + b"\r\n",
        b"--b\r\n" * 100_000,
        b"\x00" * 1_000_000,
        _part("file", PDF, '; filename="a.pdf"')[:-20],
    ],
    ids=["fields", "files", "value", "name", "headers", "boundaries", "nul", "unfinished"],
)
async def test_hostile_forms_are_refused_quickly(
    app: FastAPI, client: httpx.AsyncClient, body: bytes
) -> None:
    app.state.resources.settings.max_upload_bytes = 50 * 1024 * 1024
    started = time.perf_counter()
    response = await client.post(URL, content=body, headers=MULTIPART)
    assert response.status_code in (400, 413, 422), response.text
    assert time.perf_counter() - started < 3
    assert (await client.get(URL)).json()["items"] == []


@pytest.mark.parametrize(
    "name",
    [
        "../../../../etc/passwd.pdf",
        "..\\..\\windows\\system32\\a.pdf",
        "a'; DROP TABLE ocr_jobs;--.pdf",
        "<script>alert(1)</script>.pdf",
        "$(touch x)`id`.pdf",
        "--help.pdf",
    ],
)
async def test_file_names_are_only_text(
    client: httpx.AsyncClient, resources: Resources, name: str
) -> None:
    body = (await submit(client, name=name)).json()
    job = await load_job(resources, body["job_id"])
    assert job.storage_key == f"jobs/{job.id}/input.pdf"
    details = await client.get(body["status_url"])
    assert details.headers["Content-Type"] == "application/json"
    assert details.json()["file"]["name"] == name.replace("\\", "/").rsplit("/", 1)[-1]
