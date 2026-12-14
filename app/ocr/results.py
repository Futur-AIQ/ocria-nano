"""Where a job's files are stored."""

import uuid
from dataclasses import dataclass

from app.db.models import OutputFormat


@dataclass(frozen=True)
class ResultFile:
    name: str
    media_type: str


# Every completed job has all four, whichever format was requested.
RESULT_FILES = {
    OutputFormat.TEXT: ResultFile("result.txt", "text/plain; charset=utf-8"),
    OutputFormat.MARKDOWN: ResultFile("result.md", "text/markdown; charset=utf-8"),
    OutputFormat.JSON: ResultFile("result.json", "application/json"),
    OutputFormat.LAYOUT: ResultFile("layout.json", "application/json"),
}


JOBS_PREFIX = "jobs/"


def job_prefix(job_id: uuid.UUID) -> str:
    return f"{JOBS_PREFIX}{job_id}/"


def job_id_of(key: str) -> uuid.UUID | None:
    """The job a stored file belongs to, or None for a file this service did not store."""
    try:
        return uuid.UUID(key.removeprefix(JOBS_PREFIX).split("/")[0])
    except ValueError:
        return None


def upload_key(job_id: uuid.UUID, file_type: str) -> str:
    return f"{job_prefix(job_id)}input.{file_type}"


def result_prefix(job_id: uuid.UUID, attempt: int) -> str:
    """Separate for each attempt, so that a worker that lost its job cannot change the result."""
    return f"{job_prefix(job_id)}result-{attempt}"


def result_key(result_storage_key: str, output_format: OutputFormat) -> str:
    return f"{result_storage_key}/{RESULT_FILES[output_format].name}"
