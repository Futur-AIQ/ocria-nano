"""A client for the OCR service. Copy this file into your application; it needs only `httpx`.

async with OcrClient("http://localhost:8000", api_key) as ocr:
    with open("invoice.pdf", "rb") as file:
        job_id = await ocr.submit(file, "invoice.pdf", output_format="markdown")
    await ocr.wait(job_id)
    markdown = await ocr.result(job_id)
"""

import asyncio
import time
import uuid
from types import TracebackType
from typing import Any, BinaryIO, Self

import httpx

_JOBS = "/api/v1/ocr/jobs"
_ATTEMPTS = 5


class OcrError(Exception):
    """The service refused a request, or could not read the document."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class OcrClient:
    """Create one for the whole application, because it reuses its connections."""

    def __init__(
        self, base_url: str, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"X-API-Key": api_key},
            timeout=httpx.Timeout(60, connect=5),
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        _type: type[BaseException] | None,
        _value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self._http.aclose()

    async def submit(
        self,
        file: BinaryIO,
        filename: str,
        *,
        output_format: str = "json",
        password: str | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        """Returns the job's ID.

        Pass your own `idempotency_key`, such as your document's ID, if your application may submit
        the same document again after a restart.
        """
        data = {"output_format": output_format} | ({"password": password} if password else {})
        response = await self._request(
            "POST",
            _JOBS,
            file=(filename, file),
            data=data,
            # Every attempt sends the same key, so a repeated request cannot create a second job.
            headers={"Idempotency-Key": idempotency_key or uuid.uuid4().hex},
        )
        return response.json()["job_id"]

    async def job(self, job_id: str) -> dict[str, Any]:
        return (await self._request("GET", f"{_JOBS}/{job_id}")).json()

    async def wait(self, job_id: str, timeout_seconds: float = 1800) -> dict[str, Any]:
        """Returns the completed job. Raises OcrError if it failed or was cancelled, and
        TimeoutError if it takes too long; the job itself then goes on."""
        deadline = time.monotonic() + timeout_seconds
        pause = 1.0
        while True:
            job = await self.job(job_id)
            if job["status"] == "COMPLETED":
                return job
            if job["status"] in ("FAILED", "CANCELLED"):
                error = job["error"] or {"code": "JOB_CANCELLED", "message": "It was cancelled."}
                raise OcrError(error["code"], error["message"])
            if time.monotonic() + pause > deadline:
                raise TimeoutError(f"OCR job {job_id} is still {job['status']}")
            await asyncio.sleep(pause)
            pause = min(pause * 1.5, 10)  # ask less often the longer it takes

    async def result(self, job_id: str, output_format: str | None = None) -> str:
        """The result of a completed job. JSON formats need `json.loads`."""
        params = {"format": output_format} if output_format else {}
        response = await self._request("GET", f"{_JOBS}/{job_id}/result", params=params)
        if response.status_code == 202:
            raise OcrError("JOB_NOT_FINISHED", "Wait for the job before asking for its result.")
        return response.text

    async def _request(
        self,
        method: str,
        path: str,
        *,
        file: tuple[str, BinaryIO] | None = None,
        **options: Any,
    ) -> httpx.Response:
        """Tries again when the service is busy or cannot be reached."""
        for attempt in range(1, _ATTEMPTS + 1):
            if file is not None:
                file[1].seek(0)
                options["files"] = {"file": file}
            try:
                response = await self._http.request(method, path, **options)
            except httpx.TransportError:
                if attempt == _ATTEMPTS:
                    raise
                await asyncio.sleep(2**attempt)
                continue
            if response.status_code in (429, 503) and attempt < _ATTEMPTS:
                await asyncio.sleep(float(response.headers.get("Retry-After", 2**attempt)))
                continue
            if response.is_error:
                raise _error(response)
            return response
        raise AssertionError("unreachable")


def _error(response: httpx.Response) -> OcrError:
    try:
        error = response.json()["error"]
        return OcrError(error["code"], error["message"])
    except (ValueError, KeyError, TypeError):  # for example, from a proxy in between
        return OcrError("HTTP_ERROR", f"The service answered with status {response.status_code}.")
