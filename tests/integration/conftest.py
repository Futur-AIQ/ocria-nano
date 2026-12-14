"""Real PostgreSQL, Redis and SeaweedFS, in the same versions docker-compose.yml runs."""

import os
import re
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import (
    ExecWaitStrategy,
    HttpWaitStrategy,
    LogMessageWaitStrategy,
)

from app.api.resources import Resources
from app.core.security import generate_api_key
from app.core.settings import ApiSettings
from app.db.models import ApiClient, ApiKey
from app.main import create_app
from app.storage.s3 import ObjectStorage
from tests.conftest import SECRETS, make_settings
from tests.samples import PDF

ROOT = Path(__file__).parents[2]
URL = "/api/v1/ocr/jobs"
NewClient = Callable[..., Awaitable[httpx.AsyncClient]]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if Path(__file__).parent in item.path.parents:
            item.add_marker(pytest.mark.integration)


def _image(name: str) -> str:
    compose = (ROOT / "docker-compose.yml").read_text()
    match = re.search(rf"image: ((?:\S+/)?{name}:\S+)", compose)
    assert match, f"{name} is not in docker-compose.yml"
    return match[1]


def environment(settings: ApiSettings) -> dict[str, str]:
    """The same settings as environment variables, for code that runs in another process."""
    return {
        **os.environ,
        "POSTGRES_HOST": settings.postgres_host,
        "POSTGRES_PORT": str(settings.postgres_port),
        "REDIS_HOST": settings.redis_host,
        "REDIS_PORT": str(settings.redis_port),
        "S3_ENDPOINT_URL": settings.s3_endpoint_url,
        **{name.upper(): value for name, value in SECRETS.items()},
    }


@pytest.fixture(scope="session")
def services() -> Iterator[ApiSettings]:
    postgres = (
        DockerContainer(_image("postgres"))
        .with_env("POSTGRES_USER", "ocr")
        .with_env("POSTGRES_DB", "ocr")
        .with_env("POSTGRES_PASSWORD", SECRETS["postgres_password"])
        .with_exposed_ports(5432)
        # Over TCP: the temporary server the image runs during set-up listens only on a socket.
        .waiting_for(ExecWaitStrategy(["pg_isready", "-h", "127.0.0.1", "-U", "ocr"]))
    )
    redis = (
        DockerContainer(_image("redis"))
        .with_command(f"redis-server --requirepass {SECRETS['redis_password']}")
        .with_exposed_ports(6379)
        .waiting_for(LogMessageWaitStrategy("Ready to accept connections"))
    )
    seaweedfs = (
        DockerContainer(_image("seaweedfs"))
        .with_command(
            "server -ip=127.0.0.1 -ip.bind=127.0.0.1 -s3 -s3.ip.bind=0.0.0.0 -s3.port=8333"
        )
        .with_env("AWS_ACCESS_KEY_ID", SECRETS["s3_access_key"])
        .with_env("AWS_SECRET_ACCESS_KEY", SECRETS["s3_secret_key"])
        .with_exposed_ports(8333)
        .waiting_for(HttpWaitStrategy(8333, "/healthz").for_status_code(200))
    )
    with postgres, redis, seaweedfs:
        settings = make_settings(
            postgres_host=postgres.get_container_host_ip(),
            postgres_port=int(postgres.get_exposed_port(5432)),
            redis_host=redis.get_container_host_ip(),
            redis_port=int(redis.get_exposed_port(6379)),
            s3_endpoint_url=(
                f"http://{seaweedfs.get_container_host_ip()}:{seaweedfs.get_exposed_port(8333)}"
            ),
        )
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env=environment(settings),
            check=True,
        )
        ObjectStorage(settings).ensure_bucket()
        yield settings


@pytest.fixture
async def app(services: ApiSettings) -> AsyncIterator[FastAPI]:
    app = create_app(services.model_copy(update={"max_upload_bytes": 200_000}))
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
def resources(app: FastAPI) -> Resources:
    return app.state.resources


@pytest.fixture
async def new_client(app: FastAPI, resources: Resources) -> AsyncIterator[NewClient]:
    """Creates API clients, each with its own key."""
    opened: list[httpx.AsyncClient] = []

    async def create(**limits: int) -> httpx.AsyncClient:
        key = generate_api_key(resources.settings.api_key_pepper)
        owner = ApiClient(name=uuid.uuid4().hex, **limits)
        async with resources.session_factory.begin() as session:
            session.add(owner)
            await session.flush()
            session.add(ApiKey(client_id=owner.id, prefix=key.prefix, key_hash=key.key_hash))
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://test",
            headers={"X-API-Key": key.value},
        )
        opened.append(http)
        return http

    yield create
    for http in opened:
        await http.aclose()


@pytest.fixture
async def client(new_client: NewClient) -> httpx.AsyncClient:
    return await new_client(requests_per_minute=10_000)


async def submit(
    client: httpx.AsyncClient,
    data: bytes = PDF,
    name: str = "a.pdf",
    key: str | None = None,
    **fields: str,
) -> httpx.Response:
    headers = {"Idempotency-Key": key} if key else {}
    return await client.post(URL, files={"file": (name, data)}, data=fields, headers=headers)
