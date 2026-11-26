"""Centralized structured logging, secret redaction and request context.

Rules (design.md §12, §18, ADR-007): logs carry request/trace ids and document IDs only; never
prompts, completions, document text, API keys or raw PII. Redaction here is defense in depth, not
a licence to log sensitive values.
"""

from __future__ import annotations

import contextvars
import logging
import re
import sys
import time
import traceback
import uuid
from collections.abc import MutableMapping
from typing import Any

from pythonjsonlogger.json import JsonFormatter

from api.config import Settings

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)
trace_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)
tenant_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "tenant_id", default=None
)

REQUEST_ID_HEADER = "x-request-id"
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")

# Patterns that look like credentials. Matched text is replaced wholesale.
_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),  # OpenRouter / OpenAI style keys
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),  # Authorization header values
    re.compile(r"(?i)\b(api[_-]?key|token|password|secret)(\s*[=:]\s*)[^\s,;&\"']{4,}"),
]
_REDACTED = "[REDACTED]"
_STANDARD_ATTRS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
}

_HANDLER_NAME = "ua-structured"
_registered_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Make the filter redact this exact value wherever it appears (e.g. the configured API key)."""
    if value and len(value) >= 4:
        _registered_secrets.add(value)


def clear_registered_secrets() -> None:  # used by tests
    _registered_secrets.clear()


def redact(text: str) -> str:
    for secret in _registered_secrets:
        text = text.replace(secret, _REDACTED)
    for pattern in _PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
        else:
            text = pattern.sub(_REDACTED, text)
    return text


class RedactionFilter(logging.Filter):
    """Redacts the message, string extras and the formatted traceback of every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # malformed format args must not break logging
            message = str(record.msg)
        record.msg, record.args = redact(message), None
        for key, value in list(record.__dict__.items()):
            if key not in _STANDARD_ATTRS and isinstance(value, str):
                record.__dict__[key] = redact(value)
        if record.exc_info:
            record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


class ContextFilter(logging.Filter):
    """Adds request-scoped ids (set by the request middleware) to every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        record.trace_id = trace_id_var.get()
        record.tenant_id = tenant_id_var.get()
        return True


def configure_logging(settings: Settings) -> None:
    """Idempotent: replaces only this module's own root handler (other handlers are left alone)."""
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.addFilter(ContextFilter())
    handler.addFilter(RedactionFilter())
    if settings.log_json:
        handler.setFormatter(
            JsonFormatter(
                "%(asctime)s %(levelname)s %(name)s %(message)s "
                "%(request_id)s %(trace_id)s %(tenant_id)s",
                rename_fields={"asctime": "timestamp", "levelname": "level", "name": "logger"},
            )
        )
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s")
        )
    root = logging.getLogger()
    root.handlers[:] = [h for h in root.handlers if h.get_name() != _HANDLER_NAME] + [handler]
    root.setLevel(settings.log_level)
    # Our own access log replaces uvicorn's, which would print raw request lines.
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("httpx", "httpcore", "httpx2", "httpcore2"):  # these log full request URLs
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if settings.openrouter_api_key is not None:
        register_secret(settings.openrouter_api_key.get_secret_value())


def parse_request_id(header_value: str | None) -> str:
    """Accept a caller-supplied id only if it is a safe token; otherwise generate one."""
    if header_value and _REQUEST_ID_RE.match(header_value):
        return header_value
    return uuid.uuid4().hex


def parse_traceparent(header_value: str | None) -> str | None:
    if not header_value:
        return None
    match = _TRACEPARENT_RE.match(header_value.strip().lower())
    return match.group(1) if match else None


class RequestContextMiddleware:
    """Pure-ASGI middleware: request id, W3C trace id, X-Request-ID header and one access log line.

    The access line records method, path (no query string), status and duration. The duration is an
    observation, not a performance claim.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self.log = logging.getLogger("api.access")

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        request_id = parse_request_id(headers.get(REQUEST_ID_HEADER))
        trace_id = parse_traceparent(headers.get("traceparent"))
        scope.setdefault("state", {})["request_id"] = request_id  # read by exception handlers
        rid_token = request_id_var.set(request_id)
        tid_token = trace_id_var.set(trace_id)
        status = {"code": 500}
        started = time.perf_counter()

        async def send_wrapper(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                raw = list(message.get("headers", []))
                if not any(k.lower() == b"x-request-id" for k, _ in raw):
                    raw.append((b"x-request-id", request_id.encode("latin-1")))
                message["headers"] = raw
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            self.log.info(
                "request",
                extra={
                    "method": scope["method"],
                    "path": scope["path"],
                    "status": status["code"],
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
            request_id_var.reset(rid_token)
            trace_id_var.reset(tid_token)
