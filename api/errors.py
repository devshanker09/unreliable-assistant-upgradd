"""Centralized exception hierarchy and FastAPI exception handlers.

Every error leaves the service as ``contracts.errors.ErrorResponse``: a code, a short fixed message,
and the request id. Stack traces, upstream bodies, validation *values* and secrets never reach the
client; unexpected exceptions are logged server-side (with redaction) only.
"""

from __future__ import annotations

import logging
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from contracts.errors import HTTP_STATUS, ErrorCode, ErrorResponse

log = logging.getLogger("api.errors")


class AppError(Exception):
    """Base class. ``message`` is client-safe; ``detail`` is for logs only."""

    code: ErrorCode = ErrorCode.E_INTERNAL
    message: str = "Internal error"

    def __init__(
        self,
        message: str | None = None,
        *,
        detail: str | None = None,
        code: ErrorCode | None = None,
    ) -> None:
        if code is not None:
            self.code = code  # per-instance override for codes without a dedicated subclass
        self.message = message or type(self).message
        self.detail = detail
        super().__init__(self.message)

    @property
    def status_code(self) -> int:
        return HTTP_STATUS[self.code]


class ConfigError(AppError):
    """Required configuration is missing or invalid (e.g. no OpenRouter key/model)."""

    code = ErrorCode.E_INTERNAL
    message = "Service is not configured for this operation"


class ValidationFailed(AppError):
    code = ErrorCode.E_SCHEMA
    message = "Request validation failed"


class UpstreamLLMError(AppError):
    """The external LLM provider failed, rate-limited us, timed out or returned garbage."""

    code = ErrorCode.E_LLM_UPSTREAM
    message = "LLM provider request failed"


class InjectionRejected(AppError):
    """The injection shield rejected the input (fail-closed). Rule ids go to the audit log only."""

    code = ErrorCode.E_INJECTION
    message = "Request rejected by security policy"


class PiiProcessingFailed(AppError):
    """The PII redactor failed (fail-closed): nothing may proceed unsanitized."""

    code = ErrorCode.E_PII_FAIL
    message = "Request could not be sanitized"


class BreakerOpen(AppError):
    """The circuit breaker is open for this call (HALTED_BREAKER)."""

    code = ErrorCode.E_BREAKER_OPEN
    message = "Tool calls halted after repeated failures; contact the owning team"


def app_error_for(code: ErrorCode, detail: str | None = None) -> AppError:
    """Map a plugin failure code to its client-safe exception (design §6.7)."""
    mapping: dict[ErrorCode, type[AppError]] = {
        ErrorCode.E_INJECTION: InjectionRejected,
        ErrorCode.E_PII_FAIL: PiiProcessingFailed,
        ErrorCode.E_BREAKER_OPEN: BreakerOpen,
    }
    cls = mapping.get(code)
    return cls(detail=detail) if cls else AppError(code=code, detail=detail)


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", None) or "unknown"


def error_response(
    request: Request, code: ErrorCode, message: str, status: int | None = None
) -> JSONResponse:
    body = ErrorResponse(code=code, message=message, request_id=_request_id(request))
    return JSONResponse(
        status_code=status if status is not None else HTTP_STATUS[code],
        content=body.model_dump(mode="json", exclude_none=True),
        headers={"X-Request-ID": body.request_id},
    )


async def _handle_app_error(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(AppError, exc)
    log.warning("app_error", extra={"code": exc.code.value, "detail": exc.detail or ""})
    return error_response(request, exc.code, exc.message, exc.status_code)


async def _handle_validation(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(RequestValidationError, exc)
    # Report where the problem is, never the offending value (it may be PII or a secret).
    locs = sorted({".".join(str(p) for p in err["loc"]) for err in exc.errors()})
    message = (
        "Request validation failed: " + ", ".join(locs[:10])
        if locs
        else "Request validation failed"
    )
    return error_response(request, ErrorCode.E_SCHEMA, message[:500])


async def _handle_http(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(StarletteHTTPException, exc)
    if exc.status_code >= 500:
        code = ErrorCode.E_INTERNAL
    elif exc.status_code == 403:
        code = ErrorCode.E_RBAC
    else:
        code = ErrorCode.E_SCHEMA
    # Fixed phrases only: ``exc.detail`` can echo user input.
    phrase = {404: "Not found", 405: "Method not allowed", 403: "Forbidden"}.get(
        exc.status_code, "Request could not be processed"
    )
    return error_response(request, code, phrase, exc.status_code)


async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    log.error("unhandled_exception", exc_info=exc, extra={"exc_type": type(exc).__name__})
    return error_response(request, ErrorCode.E_INTERNAL, "Internal error")


def register_exception_handlers(app: FastAPI) -> None:
    handlers: dict[Any, Any] = {
        AppError: _handle_app_error,
        RequestValidationError: _handle_validation,
        StarletteHTTPException: _handle_http,
        Exception: _handle_unexpected,
    }
    for exc_type, handler in handlers.items():
        app.add_exception_handler(exc_type, handler)
