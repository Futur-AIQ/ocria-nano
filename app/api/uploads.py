"""Reads a document submission from a multipart request.

FastAPI reads a declared `File` parameter before it runs any dependency, so an unauthenticated
caller could make the service receive a whole upload. The endpoint therefore calls this itself,
after the API key has been checked.
"""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, BinaryIO

from fastapi import Request
from pydantic import BaseModel, ValidationError, field_validator
from starlette.datastructures import UploadFile
from starlette.types import Message

from app.core.errors import AppError
from app.db.models import OutputFormat
from app.ocr.file_types import FileType, identify, sanitize_filename

# Room for the multipart headers and the small form fields around the file.
_FORM_OVERHEAD_BYTES = 64 * 1024
_MAX_FIELD_BYTES = 1024
_MAX_PASSWORD_BYTES = 127  # the PDF format's own limit
SUPPORTED_LANGUAGES = frozenset({"en"})


class SubmissionOptions(BaseModel):
    output_format: OutputFormat = OutputFormat.JSON
    language: str = "en"
    password: str | None = None

    @field_validator("language")
    @classmethod
    def _supported(cls, value: str) -> str:
        if value not in SUPPORTED_LANGUAGES:
            raise ValueError(f"Supported languages: {', '.join(sorted(SUPPORTED_LANGUAGES))}")
        return value

    @field_validator("password")
    @classmethod
    def _password_length(cls, value: str | None) -> str | None:
        if value and len(value.encode()) > _MAX_PASSWORD_BYTES:
            raise ValueError(f"At most {_MAX_PASSWORD_BYTES} bytes")
        return value or None


@dataclass(frozen=True)
class Submission:
    file: BinaryIO
    filename: str
    file_type: FileType
    size: int
    sha256: str
    options: SubmissionOptions


@asynccontextmanager
async def read_submission(request: Request, max_upload_bytes: int) -> AsyncIterator[Submission]:
    """The validated submission. Its temporary file is deleted when the context ends."""
    limited = _limit_body(request, max_upload_bytes)
    async with limited.form(
        max_files=1, max_fields=len(SubmissionOptions.model_fields), max_part_size=_MAX_FIELD_BYTES
    ) as form:
        fields = dict(form)
        upload = fields.pop("file", None)
        if not isinstance(upload, UploadFile) or not upload.filename:
            raise _invalid("file", "A file is required, sent as multipart/form-data.")
        options = _parse_options(fields)

        size = upload.size or 0
        if size > max_upload_bytes:
            raise _too_large(max_upload_bytes)
        filename = sanitize_filename(upload.filename)
        file_type = await asyncio.to_thread(identify, upload.file, filename, upload.content_type)
        if options.password and not file_type.supports_password:
            raise _invalid("password", "A password is supported only for PDF files.")
        yield Submission(
            file=upload.file,
            filename=filename,
            file_type=file_type,
            size=size,
            sha256=await asyncio.to_thread(_sha256, upload.file),
            options=options,
        )


def _limit_body(request: Request, max_upload_bytes: int) -> Request:
    """The same request, which fails as soon as more than the allowed size has arrived."""
    limit = max_upload_bytes + _FORM_OVERHEAD_BYTES
    declared = request.headers.get("content-length", "")
    if declared.isdecimal() and int(declared) > limit:
        raise _too_large(max_upload_bytes)
    received = 0

    async def receive() -> Message:
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > limit:
            raise _too_large(max_upload_bytes)
        return message

    return Request(request.scope, receive)


def _parse_options(fields: dict[str, Any]) -> SubmissionOptions:
    unknown = fields.keys() - SubmissionOptions.model_fields.keys()
    if unknown:
        # Names only, and only a few: the caller chose them.
        raise _invalid(
            "form", "Unknown form field. Allowed: file, output_format, language, password"
        )
    try:
        return SubmissionOptions.model_validate(fields)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        raise _invalid(str(error["loc"][0]), error["msg"]) from None


def _sha256(file: BinaryIO) -> str:
    file.seek(0)
    return hashlib.file_digest(file, "sha256").hexdigest()


def _invalid(field: str, message: str) -> AppError:
    return AppError(
        "VALIDATION_ERROR",
        "The request is not valid.",
        status_code=422,
        details={"fields": [{"field": field, "message": message}]},
    )


def _too_large(max_upload_bytes: int) -> AppError:
    return AppError(
        "FILE_TOO_LARGE",
        "The file is larger than the allowed maximum.",
        status_code=413,
        details={"max_bytes": max_upload_bytes},
    )


# What FastAPI would have generated for declared form parameters.
SUBMISSION_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "output_format": {
                            "type": "string",
                            "enum": [f.value for f in OutputFormat],
                            "default": OutputFormat.JSON.value,
                        },
                        "language": {
                            "type": "string",
                            "enum": sorted(SUPPORTED_LANGUAGES),
                            "default": "en",
                        },
                        "password": {
                            "type": "string",
                            "format": "password",
                            "description": "Opens a password-protected PDF.",
                        },
                    },
                }
            }
        },
    }
}
