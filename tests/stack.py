"""Runs the complete service from docker-compose.yml, apart from any other copy of it.

It has its own project name, port, secrets and volumes, and they are deleted afterwards. It never
reads `.env`.
"""

import json
import os
import secrets
import subprocess
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).parents[1]
PROJECT = "ocr-stack-test"
_SECRETS = (
    "POSTGRES_PASSWORD",
    "REDIS_PASSWORD",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "API_KEY_PEPPER",
    "DOCUMENT_PASSWORD_KEY",
)
_UNLIMITED = 1_000_000
JOBS = "/api/v1/ocr/jobs"


class Stack:
    def __init__(self, port: int = 8010) -> None:
        self.url = f"http://127.0.0.1:{port}"
        # Only what Docker itself needs, so that settings in this shell change nothing.
        self._environment = {
            name: os.environ[name]
            for name in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")
            if name in os.environ
        }
        self._environment |= {name: secrets.token_hex(32) for name in _SECRETS}
        self._environment["API_PORT"] = str(port)

    def compose(self, *arguments: str, data: str | None = None) -> str:
        result = subprocess.run(  # noqa: S603
            ["docker", "compose", "-p", PROJECT, "--env-file", os.devnull, *arguments],  # noqa: S607
            cwd=ROOT,
            env=self._environment,
            input=data,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(f"docker compose {arguments[0]} failed:\n{result.stderr[-2000:]}")
        return result.stdout

    def up(self, workers: int = 1, **settings: object) -> None:
        """Start the service, or change it. Settings have the names used in `.env`."""
        self._environment |= {name: str(value) for name, value in settings.items()}
        self.compose("up", "-d", "--wait", "--scale", f"worker={workers}")

    def restart_workers(self, workers: int, **settings: object) -> None:
        """Replace the worker containers, so that their counters start at zero."""
        self._environment |= {name: str(value) for name, value in settings.items()}
        scale = ("--scale", f"worker={workers}")
        self.compose("up", "-d", "--wait", "--no-deps", "--force-recreate", *scale, "worker")

    def down(self) -> None:
        self.compose("down", "-v", "--timeout", "5")

    def containers(self, service: str) -> list[str]:
        return self.compose("ps", "-q", service).split()

    def new_key(self, **limits: int) -> str:
        """The API key of a new client."""
        name = uuid.uuid4().hex
        limits = {"requests_per_minute": _UNLIMITED, "max_queued_jobs": _UNLIMITED} | limits
        options = [
            part
            for option, value in limits.items()
            for part in (f"--{option.replace('_', '-')}", str(value))
        ]
        cli = ("exec", "-T", "api", "python", "-m", "app.cli")
        self.compose(*cli, "create-client", name, *options)
        return self.compose(*cli, "create-key", name).strip()

    def client(self, key: str | None = None, **limits: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.url,
            headers={"X-API-Key": key or self.new_key(**limits)},
            timeout=120,
            limits=httpx.Limits(max_connections=100),
        )

    def query(self, sql: str) -> list[dict]:
        command = 'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -At'
        data = f"select to_json(q) from ({sql}) q;"  # noqa: S608
        rows = self.compose("exec", "-T", "postgres", "sh", "-c", command, data=data)
        return [json.loads(row) for row in rows.splitlines()]

    def wait_until_idle(self, timeout: float = 900) -> None:
        deadline = time.monotonic() + timeout
        waiting = "select count(*) n from ocr_jobs where status in ('QUEUED', 'PROCESSING')"
        while self.query(waiting)[0]["n"]:
            if time.monotonic() > deadline:
                raise TimeoutError("jobs are still waiting or running")
            time.sleep(1)

    def usage(self, service: str) -> list[dict[str, float]]:
        """Processor time used and the highest memory use so far, for each container."""
        command = (
            "cat /sys/fs/cgroup/memory.peak; sed -n 's/^usage_usec //p' /sys/fs/cgroup/cpu.stat"
        )
        values = []
        for container in self.containers(service):
            output = subprocess.run(  # noqa: S603
                ["docker", "exec", container, "sh", "-c", command],  # noqa: S607
                capture_output=True,
                text=True,
                check=True,
            ).stdout.split()
            values.append(
                {"peak_memory_mb": int(output[0]) / 1024**2, "cpu_seconds": int(output[1]) / 1e6}
            )
        return values
