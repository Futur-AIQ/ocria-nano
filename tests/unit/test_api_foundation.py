import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI

from app.core.errors import AppError
from app.core.settings import ApiSettings
from app.main import create_app
from tests.conftest import make_settings


@pytest.fixture
def app(settings: ApiSettings) -> FastAPI:
    app = create_app(settings)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    @app.get("/app-error")
    async def app_error() -> None:
        raise AppError("QUEUE_FULL", "Try later.", status_code=429, headers={"Retry-After": "5"})

    @app.get("/typed")
    async def typed(count: int) -> int:
        return count

    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app, raise_app_exceptions=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        yield client


async def test_health_does_not_need_dependencies(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


async def test_ready_reports_each_failed_dependency(client: httpx.AsyncClient) -> None:
    response = await client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"postgres": "failed", "redis": "failed", "storage": "failed"},
    }


async def test_unexpected_error_hides_details(client: httpx.AsyncClient) -> None:
    response = await client.get("/boom")
    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "INTERNAL_ERROR"
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert "secret internal detail" not in response.text


async def test_app_error_keeps_status_code_and_headers(client: httpx.AsyncClient) -> None:
    response = await client.get("/app-error")
    assert (response.status_code, response.headers["Retry-After"]) == (429, "5")
    assert response.json()["error"]["code"] == "QUEUE_FULL"


async def test_validation_error_does_not_echo_input(client: httpx.AsyncClient) -> None:
    response = await client.get("/typed", params={"count": "private-value"})
    assert response.status_code == 422
    assert response.json()["error"]["details"]["fields"][0]["field"] == "query.count"
    assert "private-value" not in response.text


async def test_unknown_route_uses_the_error_format(client: httpx.AsyncClient) -> None:
    response = await client.get("/nope")
    assert (response.status_code, response.json()["error"]["code"]) == (404, "NOT_FOUND")


@pytest.mark.parametrize(
    ("supplied", "kept"), [("abcd-1234_OK", True), ("short", False), ("bad id\twith spaces", False)]
)
async def test_request_id_is_kept_only_when_safe(
    client: httpx.AsyncClient, supplied: str, kept: bool
) -> None:
    response = await client.get("/health", headers={"X-Request-ID": supplied})
    assert (response.headers["X-Request-ID"] == supplied) is kept


async def test_access_log_omits_the_query_string(
    app: FastAPI, settings: ApiSettings, capsys: pytest.CaptureFixture[str]
) -> None:
    logged_app = create_app(settings)  # reconfigures logging onto the captured stdout
    transport = httpx.ASGITransport(logged_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.get("/health", params={"q": "private-value"})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    ours = [line for line in lines if line["logger"] != "httpx"]  # the test client logs its URLs
    access = [line for line in ours if line["event"] == "http_request"]
    assert [(a["path"], a["status"]) for a in access] == [("/health", 200)]
    assert access[0]["request_id"]
    assert "private-value" not in json.dumps(ours)


async def test_cors_allows_only_configured_origins() -> None:
    app = create_app(make_settings(cors_allowed_origins=["https://app.example"]))
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        allowed = await client.get("/health", headers={"Origin": "https://app.example"})
        other = await client.get("/health", headers={"Origin": "https://evil.example"})
    assert allowed.headers["access-control-allow-origin"] == "https://app.example"
    assert "access-control-allow-origin" not in other.headers


async def test_docs_can_be_disabled() -> None:
    transport = httpx.ASGITransport(create_app(make_settings(docs_enabled=False)))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404
