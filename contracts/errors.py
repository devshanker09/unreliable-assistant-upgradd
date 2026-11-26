"""Error codes and the public error body (design.md §6.7).

The set of codes is the one fixed in the locked design; do not add codes without a design change.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class ErrorCode(StrEnum):
    E_SCHEMA = "E_SCHEMA"
    E_RBAC = "E_RBAC"
    E_IDEMPOTENT_REPLAY = "E_IDEMPOTENT_REPLAY"
    E_INJECTION = "E_INJECTION"
    E_PII_FAIL = "E_PII_FAIL"
    E_MCP_TIMEOUT = "E_MCP_TIMEOUT"
    E_BREAKER_OPEN = "E_BREAKER_OPEN"
    E_APPROVAL_PENDING = "E_APPROVAL_PENDING"
    E_ABSTAIN = "E_ABSTAIN"
    E_LLM_UPSTREAM = "E_LLM_UPSTREAM"
    E_INTERNAL = "E_INTERNAL"


# Default HTTP status per code (design.md §6.7).
HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.E_SCHEMA: 422,
    ErrorCode.E_RBAC: 403,
    ErrorCode.E_IDEMPOTENT_REPLAY: 200,
    ErrorCode.E_INJECTION: 400,
    ErrorCode.E_PII_FAIL: 400,
    ErrorCode.E_MCP_TIMEOUT: 504,
    ErrorCode.E_BREAKER_OPEN: 503,
    ErrorCode.E_APPROVAL_PENDING: 202,
    ErrorCode.E_ABSTAIN: 200,
    ErrorCode.E_LLM_UPSTREAM: 502,
    ErrorCode.E_INTERNAL: 500,
}


class ErrorResponse(BaseModel):
    """Body of every error response. Never carries stack traces, secrets or document text."""

    model_config = ConfigDict(extra="forbid")

    code: ErrorCode
    message: str = Field(max_length=500)
    request_id: str
    tenant_id: str | None = None
