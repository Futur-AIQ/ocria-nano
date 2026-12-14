import json
import logging

import pytest
import structlog

from app.core.logging import REDACTED, configure_logging


def _configure() -> None:
    # Called in the test body: pytest swaps the root handlers between fixtures and the test.
    configure_logging(level="INFO", service="test")


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_lines_are_json_with_service_and_level(capsys: pytest.CaptureFixture[str]) -> None:
    _configure()
    structlog.get_logger("a").info("started", job_id="j1")
    logging.getLogger("uvicorn.error").warning("plain %s", "record")
    first, second = _lines(capsys)
    assert (first["event"], first["service"], first["level"]) == ("started", "test", "info")
    assert first["job_id"] == "j1"
    assert (second["event"], second["level"]) == ("plain record", "warning")


def test_sensitive_fields_are_redacted_at_any_depth(capsys: pytest.CaptureFixture[str]) -> None:
    _configure()
    structlog.get_logger("a").info(
        "x", api_key="k", Text="t", nested={"password": "p", "items": [{"markdown": "m"}]}, ok=1
    )
    (line,) = _lines(capsys)
    assert line["api_key"] == line["Text"] == REDACTED
    assert line["nested"] == {"password": REDACTED, "items": [{"markdown": REDACTED}]}
    assert line["ok"] == 1


def test_tracebacks_do_not_include_local_variables(capsys: pytest.CaptureFixture[str]) -> None:
    _configure()

    def fail() -> None:
        document_text = "confidential-" + "contents"
        raise ValueError(f"failed after {len(document_text)} characters")

    try:
        fail()
    except ValueError:
        structlog.get_logger("a").exception("boom")
    (line,) = _lines(capsys)
    assert line["exception"][0]["exc_type"] == "ValueError"
    assert "confidential-contents" not in json.dumps(line)
