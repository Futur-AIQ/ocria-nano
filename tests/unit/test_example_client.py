import io
from collections.abc import Callable

import httpx
import pytest

from examples import ocr_client
from examples.ocr_client import OcrClient, OcrError

Answer = httpx.Response | Exception
JOB = {"job_id": "1", "status": "QUEUED", "error": None}


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The client's waiting times, without the wait."""
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(ocr_client.asyncio, "sleep", sleep)
    return pauses


def service(answers: list[Answer]) -> tuple[OcrClient, list[httpx.Request]]:
    """A client whose service gives these answers, and the requests it received."""
    requests: list[httpx.Request] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        await request.aread()
        requests.append(request)
        reply = answers[len(requests) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    transport = httpx.MockTransport(answer)
    return OcrClient("http://ocr", "the-key", transport=transport), requests


async def test_repeated_submission_sends_the_whole_file_and_the_same_key(
    pauses: list[float],
) -> None:
    client, requests = service(
        [
            httpx.ConnectError("refused"),
            httpx.Response(503, headers={"Retry-After": "10"}),
            httpx.Response(429, headers={"Retry-After": "30"}),
            httpx.Response(202, json=JOB),
        ]
    )
    assert await client.submit(io.BytesIO(b"content"), "a.pdf", password="pw") == "1"
    assert pauses == [2, 10, 30]
    assert len({request.headers["Idempotency-Key"] for request in requests}) == 1
    for request in requests:
        assert b"content" in request.content
        assert b"pw" in request.content
        assert request.headers["X-API-Key"] == "the-key"


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (lambda: httpx.Response(503), OcrError),
        (lambda: httpx.ConnectError("refused"), httpx.ConnectError),
    ],
)
async def test_gives_up_in_the_end(
    pauses: list[float], answer: Callable[[], Answer], expected: type[Exception]
) -> None:
    client, requests = service([answer() for _ in range(10)])
    with pytest.raises(expected):
        await client.job("1")
    assert len(requests) == 5


async def test_refusals_are_not_repeated(pauses: list[float]) -> None:
    body = {"error": {"code": "FILE_TOO_LARGE", "message": "Too large."}}
    client, requests = service([httpx.Response(413, json=body)])
    with pytest.raises(OcrError) as error:
        await client.submit(io.BytesIO(b"x"), "a.pdf")
    assert error.value.code == "FILE_TOO_LARGE"
    assert len(requests) == 1


async def test_wait_returns_the_completed_job(pauses: list[float]) -> None:
    states = ["QUEUED", "PROCESSING", "PROCESSING", "COMPLETED"]
    client, _ = service([httpx.Response(200, json=JOB | {"status": state}) for state in states])
    assert (await client.wait("1"))["status"] == "COMPLETED"
    assert pauses == [1, 1.5, 2.25]


@pytest.mark.parametrize(
    ("job", "code"),
    [
        (
            {"status": "FAILED", "error": {"code": "EMPTY_DOCUMENT", "message": ""}},
            "EMPTY_DOCUMENT",
        ),
        ({"status": "CANCELLED", "error": None}, "JOB_CANCELLED"),
    ],
)
async def test_wait_raises_when_there_will_be_no_result(
    pauses: list[float], job: dict, code: str
) -> None:
    client, _ = service([httpx.Response(200, json=JOB | job)])
    with pytest.raises(OcrError) as error:
        await client.wait("1")
    assert error.value.code == code


async def test_wait_ends_at_its_time_limit(pauses: list[float]) -> None:
    client, _ = service([httpx.Response(200, json=JOB)])
    with pytest.raises(TimeoutError):
        await client.wait("1", timeout_seconds=0.5)


async def test_result_of_an_unfinished_job_is_an_error(pauses: list[float]) -> None:
    client, _ = service([httpx.Response(202, json=JOB)])
    with pytest.raises(OcrError):
        await client.result("1")
