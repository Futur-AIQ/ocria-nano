"""Real LibreOffice, LiteParse and OCRia-nano. Run them in the worker-test image."""

import os
import shutil
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import pytest
from liteparse import models
from PIL import Image, ImageDraw, ImageFont

from app.core.settings import WorkerSettings
from app.ocr.processor import DocumentProcessor
from app.worker.limits import limit_process
from tests.conftest import SECRETS

SCAN_LINES = ("Invoice 4711", "Total amount 250.00", "Payment within 30 days")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    installed = shutil.which("soffice") and any(
        model.name == "ocria-nano" and model.complete for model in models.list()
    )
    for item in items:
        if Path(__file__).parent in item.path.parents:
            item.add_marker(pytest.mark.ocr)
            # In the test image a missing part is a failure, not a reason to skip.
            if not installed and not os.environ.get("OCR_TESTS_REQUIRED"):
                item.add_marker(pytest.mark.skip(reason="needs the worker-test image"))


def worker_settings(**overrides: object) -> WorkerSettings:
    return WorkerSettings(_env_file=None, **{**SECRETS, **overrides})


@pytest.fixture(scope="session", autouse=True)
def worker_limits() -> None:
    """The same limits as in a real worker, so that they cannot break normal documents."""
    limit_process(worker_settings().process_memory_bytes)


@pytest.fixture(scope="session")
def processor() -> Iterator[DocumentProcessor]:
    processor = DocumentProcessor(worker_settings())
    yield processor
    processor.close()


@pytest.fixture
def new_processor() -> Iterator[Callable[..., DocumentProcessor]]:
    created: list[DocumentProcessor] = []

    def create(**overrides: object) -> DocumentProcessor:
        created.append(DocumentProcessor(worker_settings(**overrides)))
        return created[-1]

    yield create
    for processor in created:
        processor.close()


def draw_page(lines: Iterable[str], size: int) -> Image.Image:
    """An A4 page at 150 DPI, as a scanner would produce it."""
    page = Image.new("RGB", (1240, 1754), "white")
    draw, font = ImageDraw.Draw(page), ImageFont.load_default(size=size)
    for number, line in enumerate(lines):
        draw.text((150, 200 + number * size * 1.8), line, fill="black", font=font)
    return page


@pytest.fixture(scope="session")
def scan() -> Image.Image:
    return draw_page(SCAN_LINES, size=44)
