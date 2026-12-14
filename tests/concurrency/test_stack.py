import asyncio
import re
import subprocess
import time
import uuid
from collections import Counter

import httpx
import pytest

from examples.fastapi_app import app as example
from tests.documents import LINES_PER_PAGE, marker, scanned_pdf, table
from tests.stack import JOBS, Stack


async def submit(
    client: httpx.AsyncClient, name: str, data: bytes, file_type: str = "pdf", key: str = ""
) -> httpx.Response:
    headers = {"Idempotency-Key": key} if key else {}
    files = {"file": (f"{name}.{file_type}", data)}
    return await client.post(JOBS, files=files, data={"output_format": "text"}, headers=headers)


async def finish(client: httpx.AsyncClient, job_id: str) -> dict:
    async with asyncio.timeout(600):
        while True:
            response = await client.get(f"{JOBS}/{job_id}")
            job = response.raise_for_status().json()
            if job["status"] not in ("QUEUED", "PROCESSING"):
                return job
            await asyncio.sleep(0.5)


async def text_of(client: httpx.AsyncClient, job_id: str) -> str:
    return (await client.get(f"{JOBS}/{job_id}/result")).raise_for_status().text


def markers_in(text: str) -> list[str]:
    return re.findall(r"Document \d+ page \d+", text)


def attempts(stack: Stack, job_ids: list[str]) -> Counter[int]:
    ids = ", ".join(f"'{job_id}'" for job_id in job_ids)
    rows = stack.query(f"select attempts from ocr_jobs where id in ({ids})")  # noqa: S608
    return Counter(row["attempts"] for row in rows)


async def test_ten_simultaneous_documents_from_five_clients(stack: Stack) -> None:
    clients = [stack.client() for _ in range(5)]
    names = [str(101 + number) for number in range(10)]
    documents = [scanned_pdf(name, 3) for name in names]
    owners = [clients[number % 5] for number in range(10)]

    responses = await asyncio.gather(*map(submit, owners, names, documents))
    assert [response.status_code for response in responses] == [202] * 10
    ids = [response.json()["job_id"] for response in responses]

    jobs = await asyncio.gather(*map(finish, owners, ids))
    assert {job["status"] for job in jobs} == {"COMPLETED"}
    for owner, name, job_id in zip(owners, names, ids, strict=True):
        text = await text_of(owner, job_id)
        assert markers_in(text) == [marker(name, page) for page in (1, 2, 3)]
    # Nobody sees another client's job.
    for number, job_id in enumerate(ids):
        other = clients[(number + 1) % 5]
        assert (await other.get(f"{JOBS}/{job_id}")).status_code == 404
        assert (await other.get(f"{JOBS}/{job_id}/result")).status_code == 404

    assert attempts(stack, ids) == {1: 10}
    # Both containers worked.
    logs = [
        subprocess.run(  # noqa: S603, ASYNC221
            ["docker", "logs", container],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        )
        for container in stack.containers("worker")
    ]
    started = [sum(job_id in log.stdout + log.stderr for job_id in ids) for log in logs]
    assert len(started) == 2
    assert min(started) > 0
    assert sum(started) == 10


async def test_simultaneous_duplicates_run_once(stack: Stack) -> None:
    client = stack.client()
    document = scanned_pdf("201", 1)
    responses = await asyncio.gather(
        *(submit(client, "201", document, key="same") for _ in range(10))
    )
    assert Counter(response.status_code for response in responses) == {202: 1, 200: 9}
    ids = {response.json()["job_id"] for response in responses}
    assert len(ids) == 1
    assert (await finish(client, *ids))["status"] == "COMPLETED"
    assert len((await client.get(JOBS)).json()["items"]) == 1
    assert attempts(stack, list(ids)) == {1: 1}


async def test_full_queue_refuses_and_recovers(stack: Stack) -> None:
    client, other = stack.client(max_queued_jobs=5), stack.client()
    document = scanned_pdf("301", 2)
    responses = await asyncio.gather(*(submit(client, "301", document) for _ in range(30)))
    accepted = [response.json()["job_id"] for response in responses if response.status_code == 202]
    refused = [response for response in responses if response.status_code != 202]
    assert len(accepted) >= 5
    assert refused
    for response in refused:
        assert response.status_code == 429
        assert int(response.headers["Retry-After"]) > 0
    # One client's full queue is not everybody's.
    short = (await submit(other, "401", table("401"), "csv")).json()["job_id"]
    jobs = await asyncio.gather(*(finish(client, job_id) for job_id in accepted))
    assert {job["status"] for job in jobs} == {"COMPLETED"}
    assert (await finish(other, short))["status"] == "COMPLETED"
    # Everything that was accepted is there, and nothing that was refused.
    page = (await client.get(JOBS, params={"limit": 100})).json()
    assert sorted(job["job_id"] for job in page["items"]) == sorted(accepted)
    again = await submit(client, "301", document)
    assert again.status_code == 202
    assert (await finish(client, again.json()["job_id"]))["status"] == "COMPLETED"


async def test_killed_worker_loses_no_job(stack: Stack) -> None:
    client = stack.client()
    names = [str(501 + number) for number in range(8)]
    documents = [scanned_pdf(name, 5) for name in names]
    responses = await asyncio.gather(*(map(submit, [client] * 8, names, documents)))
    ids = [response.json()["job_id"] for response in responses]
    running = "select count(*) n from ocr_jobs where status = 'PROCESSING'"
    async with asyncio.timeout(60):
        while stack.query(running)[0]["n"] < 4:  # noqa: ASYNC110
            await asyncio.sleep(0.2)
    await asyncio.sleep(1)
    victim = stack.containers("worker")[0]
    subprocess.run(["docker", "kill", victim], check=True, capture_output=True)  # noqa: S603, S607, ASYNC221

    jobs = await asyncio.gather(*(finish(client, job_id) for job_id in ids))
    assert {job["status"] for job in jobs} == {"COMPLETED"}
    for name, job_id in zip(names, ids, strict=True):
        text = await text_of(client, job_id)
        assert markers_in(text) == [marker(name, page) for page in range(1, 6)]
    count = attempts(stack, ids)
    assert set(count) == {1, 2}
    assert 1 <= count[2] <= 2  # only the jobs of the killed container
    stack.up(workers=2)


async def test_longest_document_does_not_block_others(stack: Stack) -> None:
    owner, other = stack.client(), stack.client()
    document = await asyncio.to_thread(scanned_pdf, "601", 200)
    long = (await submit(owner, "601", document)).json()["job_id"]
    started = time.monotonic()
    short = [(await submit(other, "701", scanned_pdf("701", 1))).json()["job_id"] for _ in range(5)]
    await asyncio.gather(*(finish(other, job_id) for job_id in short))
    assert time.monotonic() - started < 60
    assert (await owner.get(f"{JOBS}/{long}")).json()["status"] == "PROCESSING"

    job = await finish(owner, long)
    assert job["status"] == "COMPLETED", job
    assert job["file"]["page_count"] == 200
    print(f"\n200 pages: {job['processing_seconds']:.0f} s")
    text = await text_of(owner, long)
    assert markers_in(text) == [marker("601", page) for page in range(1, 201)]
    lines = [line for line in text.splitlines() if re.match(r"\s*\d+\. ", line)]
    assert len(lines) >= 0.99 * 200 * (LINES_PER_PAGE - 1)
    for output_format in ("markdown", "json", "layout"):
        result = await owner.get(f"{JOBS}/{long}/result", params={"format": output_format})
        assert result.status_code == 200


async def test_document_with_too_many_pages_fails_quickly(stack: Stack) -> None:
    client = stack.client()
    document = await asyncio.to_thread(scanned_pdf, "801", 201)
    job = await finish(client, (await submit(client, "801", document)).json()["job_id"])
    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "TOO_MANY_PAGES"
    assert job["processing_seconds"] < 10


async def test_example_application(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """The example in examples/, as a user of that application sees it."""
    monkeypatch.setenv("OCR_URL", stack.url)
    monkeypatch.setenv("OCR_API_KEY", stack.new_key())
    transport = httpx.ASGITransport(example)
    async with (
        example.router.lifespan_context(example),
        httpx.AsyncClient(transport=transport, base_url="http://app") as browser,
    ):
        files = {"file": ("scan.pdf", scanned_pdf("901", 2))}
        uploaded = await browser.post("/documents", files=files)
        assert uploaded.status_code == 202, uploaded.text
        url = f"/documents/{uploaded.json()['document_id']}"
        async with asyncio.timeout(60):
            while (  # noqa: ASYNC110
                document := (await browser.get(url)).json()
            )["status"] != "COMPLETED":
                await asyncio.sleep(0.5)
        assert markers_in(document["markdown"]) == [marker("901", page) for page in (1, 2)]

        refused = await browser.post("/documents", files={"file": ("a.exe", b"x")})
        assert refused.status_code == 422
        assert "UNSUPPORTED_FILE_TYPE" in refused.text
        assert (await browser.get(f"/documents/{uuid.uuid4()}")).status_code == 404
