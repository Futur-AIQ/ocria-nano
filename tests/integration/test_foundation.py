import subprocess
import sys

import httpx
import pytest
from botocore.exceptions import ClientError
from sqlalchemy.exc import IntegrityError

from app.core.settings import ApiSettings
from app.db.models import ApiClient, OcrJob
from app.db.session import create_engine, create_session_factory
from app.main import create_app
from app.storage.s3 import ObjectStorage
from tests.conftest import make_settings
from tests.integration.conftest import ROOT, environment


async def _ready(settings: ApiSettings) -> httpx.Response:
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client,
    ):
        return await client.get("/health/ready")


async def test_ready_when_all_dependencies_respond(services: ApiSettings) -> None:
    response = await _ready(services)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"


@pytest.mark.parametrize(
    ("change", "failed"),
    [
        ({"postgres_password": "wrong"}, "postgres"),
        ({"redis_password": "wrong"}, "redis"),
        ({"s3_secret_key": "wrong"}, "storage"),
        ({"s3_bucket": "missing-bucket"}, "storage"),
    ],
)
async def test_not_ready_names_only_the_failed_dependency(
    services: ApiSettings, change: dict[str, str], failed: str
) -> None:
    connection = services.model_dump(
        include={"postgres_host", "postgres_port", "redis_host", "redis_port", "s3_endpoint_url"}
    )
    response = await _ready(make_settings(**{**connection, **change}))
    assert response.status_code == 503
    assert [name for name, ok in response.json()["checks"].items() if ok == "failed"] == [failed]


def test_migrations_match_the_models(services: ApiSettings) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
        cwd=ROOT,
        env=environment(services),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_ensure_bucket_is_repeatable_and_needs_credentials(services: ApiSettings) -> None:
    assert ObjectStorage(services).ensure_bucket() is False
    intruder = ObjectStorage(
        make_settings(s3_endpoint_url=services.s3_endpoint_url, s3_access_key="someone-else")
    )
    with pytest.raises(ClientError) as error:
        intruder.check()
    assert error.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403


def _job(client: ApiClient, **values: object) -> OcrJob:
    defaults = {
        "client_id": client.id,
        "original_filename": "a.pdf",
        "file_type": "pdf",
        "file_size": 1,
        "content_sha256": "0" * 64,
        "output_format": "text",
        "storage_key": "k",
    }
    return OcrJob(**{**defaults, **values})


async def test_job_constraints(services: ApiSettings) -> None:
    engine = create_engine(services)
    sessions = create_session_factory(engine)
    try:
        async with sessions.begin() as session:
            first, second = ApiClient(name="constraints-1"), ApiClient(name="constraints-2")
            session.add_all([first, second])
            await session.flush()
            # The idempotency key is unique per client, and jobs without one do not collide.
            session.add_all(
                [
                    _job(first, idempotency_key="same"),
                    _job(second, idempotency_key="same"),
                    _job(first),
                    _job(first),
                ]
            )
        for invalid in ({"idempotency_key": "same"}, {"status": "UNKNOWN"}):
            with pytest.raises(IntegrityError):
                async with sessions.begin() as session:
                    session.add(_job(first, **invalid))
    finally:
        await engine.dispose()
