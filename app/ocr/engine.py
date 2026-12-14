"""Runs LiteParse in a separate, long-lived process.

The process loads the models once. One that takes too long or crashes is replaced, so a bad document
cannot take the worker down with it.
"""

import os
import time
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from typing import Any

from liteparse import LiteParse, ParseError, ParseResult, ParseTimeoutError, models

from app.core.settings import WorkerSettings
from app.ocr.errors import DocumentError, EngineError

# LiteParse reports every failure as a ParseError; these prefixes mean that the file is at fault.
_DOCUMENT_FAILURES = ("PDF error", "image error", "conversion error")
# The OCR process keeps every decoded page image until it is done with the document: 9 MB for an A4
# page at 300 DPI, and 35 MB at 600 DPI. A longer document is therefore read in parts, each by a new
# process, which takes about half a second to start.
PAGES_PER_PROCESS = 20
_MARKDOWN_PAGE_SEPARATOR = "\n\n-----\n\n"  # LiteParse's own


class OcrEngine:
    """Parses one document at a time. Create one per worker process."""

    def __init__(self, settings: WorkerSettings) -> None:
        self.backend = settings.ocr_backend
        self.liteparse_version = version("liteparse")
        self.model_version = _installed_model_version() if self.backend == "ocria-nano" else None
        # ONNX Runtime reads this when it starts, in the process that LiteParse is about to create.
        os.environ["ORT_INTRA_OP_NUM_THREADS"] = str(settings.ocr_threads)
        self._timeout = settings.ocr_timeout_seconds
        self._options: dict[str, Any] = {
            "ocr_backend": self.backend,
            "ocr_language": "eng",  # used by Tesseract only; OCRia-nano detects the script itself
            "output_format": "markdown",  # plain text, blocks and text items come with it
            "extract_blocks": True,
            "extract_document_metadata": True,
            "include_complexity": True,
            "continue_on_page_error": True,
            # Markdown would otherwise leave out what looks like a page header or footer, which can
            # be an invoice number or the first rows of a table.
            "keep_headers_footers": True,
            # Markdown would otherwise link to image files that are not part of the result.
            "image_mode": "off",
            "max_pages": settings.max_pages,
            "num_workers": settings.ocr_parallel_pages,
            "quiet": True,
            "pool_size": 1,
        }
        # For short documents. Its process keeps running between them.
        self._parser: LiteParse | None = None

    def _new_parser(self, **options: Any) -> LiteParse:
        """Also starts its process."""
        return LiteParse(**{"parse_timeout": self._timeout, **self._options, **options})

    def parse(self, path: Path, page_count: int) -> ParseResult:
        if page_count <= PAGES_PER_PROCESS:
            self._parser = self._parser or self._new_parser()
            return self._parse(self._parser, path)

        self.close()  # so that it does not use memory next to the processes below
        deadline = time.monotonic() + self._timeout
        parts = []
        for first in range(1, page_count + 1, PAGES_PER_PROCESS):
            last = min(first + PAGES_PER_PROCESS - 1, page_count)
            # A tiny limit, if no time is left, ends in the same error as any other.
            time_left = max(deadline - time.monotonic(), 0.001)
            parser = self._new_parser(target_pages=f"{first}-{last}", parse_timeout=time_left)
            try:
                parts.append(self._parse(parser, path))
            finally:
                parser.close()
        return replace(
            parts[0],
            pages=[page for part in parts for page in part.pages],
            page_errors=[error for part in parts for error in part.page_errors],
            text=_MARKDOWN_PAGE_SEPARATOR.join(part.text for part in parts if part.text),
        )

    def _parse(self, parser: LiteParse, path: Path) -> ParseResult:
        try:
            return parser.parse(path)
        except ParseTimeoutError:
            raise DocumentError(
                "PROCESSING_TIMEOUT", "Reading the document took longer than allowed."
            ) from None
        except ParseError as exc:
            # The parent raises plain messages; the pool adds the original error's type in front.
            message = str(exc).removeprefix("RuntimeError: ").removeprefix("ValueError: ")
            if message.startswith(_DOCUMENT_FAILURES):
                raise DocumentError(
                    "CORRUPT_DOCUMENT", "The document is damaged and cannot be read."
                ) from None
            raise EngineError(message.split(":")[0]) from None

    def close(self) -> None:
        if self._parser is not None:
            self._parser.close()
            self._parser = None


def require_backend(backend: str) -> None:
    """Raises EngineError if this machine cannot run the backend."""
    if backend == "ocria-nano":
        _installed_model_version()


def _installed_model_version() -> str:
    for model in models.list():
        if model.name == "ocria-nano" and model.complete and model.version:
            return model.version
    raise EngineError("The OCRia-nano model is not installed")
