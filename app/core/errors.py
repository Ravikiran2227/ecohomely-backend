"""Consistent API error format.

Every error response has the shape::

    {"error": {"code": "<code>", "message": "<text>", "details": <any|null>}}

Codes mirror the Worker App's `RepositoryFailureKind` (see
`docs/worker_api_contract.md` in the Flutter project) so a future remote
repository can map them one-to-one.
"""

import logging
from enum import StrEnum
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.request_context import REQUEST_ID_HEADER, log_context

logger = logging.getLogger(__name__)


class ErrorCode(StrEnum):
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    VALIDATION = "validation"
    CONFLICT = "conflict"
    RATE_LIMITED = "rate_limited"  # T-M1a: contract section 1 (429 with Retry-After)
    UNAVAILABLE = "unavailable"
    INTERNAL = "internal"


STATUS_BY_CODE: dict[ErrorCode, int] = {
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.VALIDATION: 422,
    ErrorCode.CONFLICT: 409,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.UNAVAILABLE: 503,
    ErrorCode.INTERNAL: 500,
}


class ApiError(Exception):
    """Raise from routes/dependencies to return a structured error."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers

    @property
    def status_code(self) -> int:
        return STATUS_BY_CODE[self.code]


def error_body(code: ErrorCode, message: str, details: Any = None) -> dict[str, Any]:
    return {"error": {"code": code.value, "message": message, "details": details}}


def _code_for_status(status: int) -> ErrorCode:
    for code, code_status in STATUS_BY_CODE.items():
        if code_status == status:
            return code
    return ErrorCode.INTERNAL if status >= 500 else ErrorCode.VALIDATION


async def _api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        error_body(exc.code, exc.message, exc.details),
        status_code=exc.status_code,
        headers=exc.headers,
    )


async def _validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    details = [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg"), "type": err.get("type")}
        for err in exc.errors()
    ]
    return JSONResponse(
        error_body(ErrorCode.VALIDATION, "Request validation failed.", details),
        status_code=422,
    )


async def _http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = _code_for_status(exc.status_code)
    message = exc.detail if isinstance(exc.detail, str) else "Request failed."
    return JSONResponse(
        error_body(code, message),
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    """Starlette answers an unhandled exception from ServerErrorMiddleware,
    OUTSIDE every user middleware, so neither `RequestIdMiddleware` nor the
    HSTS middleware sees this response (Instant Cycle 6 WS3, F7 / O-WS3-7).
    The request id (stored in the scope by the middleware) and the configured
    HSTS header are therefore set here; the body is unchanged."""
    request_id = getattr(request.state, "request_id", None)
    with log_context(request_id=request_id):
        logger.exception("Unhandled error", exc_info=exc)
    headers: dict[str, str] = {}
    if request_id:
        headers[REQUEST_ID_HEADER] = request_id
    hsts = getattr(request.app.state, "hsts_header", None)
    if hsts:
        headers["Strict-Transport-Security"] = hsts
    return JSONResponse(
        error_body(ErrorCode.INTERNAL, "An unexpected error occurred."),
        status_code=500,
        headers=headers or None,
    )


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, _validation_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, _unhandled_handler)
