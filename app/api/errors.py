"""Turns every error into the same JSON shape, without leaking internals."""

from http import HTTPStatus
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from app.core.errors import AppError
from app.middleware.request_context import REQUEST_ID_HEADER
from app.schemas.common import ErrorBody, ErrorResponse
from app.storage.s3 import StorageError

logger = structlog.get_logger(__name__)


def _response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    body = ErrorResponse(
        error=ErrorBody(code=code, message=message, request_id=request_id, details=details)
    )
    response = JSONResponse(
        body.model_dump(exclude_none=True), status_code=status_code, headers=headers
    )
    if request_id:
        response.headers[REQUEST_ID_HEADER] = request_id
    return response


async def _app_error(request: Request, exc: AppError) -> JSONResponse:
    return _response(
        request, exc.status_code, exc.code, exc.message, details=exc.details, headers=exc.headers
    )


async def _http_error(request: Request, exc: HTTPException) -> JSONResponse:
    status = HTTPStatus(exc.status_code)
    return _response(
        request, exc.status_code, status.name, status.phrase, headers=dict(exc.headers or {})
    )


async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Pydantic's errors include the rejected input; return only where it was and why.
    fields = [
        {"field": ".".join(str(part) for part in e["loc"]), "message": e["msg"]}
        for e in exc.errors()
    ]
    return _response(
        request, 422, "VALIDATION_ERROR", "The request is not valid.", details={"fields": fields}
    )


async def _dependency_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error("dependency_unavailable", error_type=type(exc).__name__)
    return _response(
        request,
        503,
        "SERVICE_UNAVAILABLE",
        "The service is temporarily unavailable. Try again shortly.",
        headers={"Retry-After": "10"},
    )


async def _client_disconnect(request: Request, _exc: Exception) -> JSONResponse:
    # Nobody receives this; it keeps an abandoned upload from being logged as a server error.
    return _response(request, 400, "CLIENT_DISCONNECTED", "The upload was interrupted.")


async def _unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error(
        "unhandled_error",
        request_id=getattr(request.state, "request_id", None),
        error_type=type(exc).__name__,
    )
    return _response(request, 500, "INTERNAL_ERROR", "An unexpected error occurred.")


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error)  # type: ignore[arg-type]
    app.add_exception_handler(HTTPException, _http_error)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, _validation_error)  # type: ignore[arg-type]
    for dependency_error in (StorageError, OperationalError, PoolTimeoutError):
        app.add_exception_handler(dependency_error, _dependency_error)
    app.add_exception_handler(ClientDisconnect, _client_disconnect)
    app.add_exception_handler(Exception, _unexpected_error)
