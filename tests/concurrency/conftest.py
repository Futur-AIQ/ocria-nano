"""The complete service with the real OCR engine. These tests take several minutes."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.stack import Stack


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if Path(__file__).parent in item.path.parents:
            item.add_marker(pytest.mark.stack)
            if not os.environ.get("STACK_TESTS"):
                item.add_marker(pytest.mark.skip(reason="set STACK_TESTS=1 to run"))


@pytest.fixture(scope="session")
def stack() -> Iterator[Stack]:
    """Two worker containers with two jobs each."""
    stack = Stack()
    try:
        stack.compose("build")
        stack.up(
            workers=2,
            OCR_WORKER_CONCURRENCY=2,
            WORKER_MEMORY="2g",
            JOB_LEASE_SECONDS=10,
            JOB_RETRY_DELAY_SECONDS=1,
            RECOVERY_INTERVAL_SECONDS=2,
        )
        yield stack
    finally:
        stack.down()
