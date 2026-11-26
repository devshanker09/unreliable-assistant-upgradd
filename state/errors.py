"""State-store domain errors. Messages never contain tenant data, PII or credentials."""

from __future__ import annotations

from contracts.errors import ErrorCode


class StateError(Exception):
    def __init__(self, code: ErrorCode, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason  # a short machine-readable label, never user content


class TenantScopeError(StateError):
    def __init__(self, reason: str) -> None:
        super().__init__(ErrorCode.E_RBAC, reason)


class SchemaRejected(StateError):
    def __init__(self, reason: str) -> None:
        super().__init__(ErrorCode.E_SCHEMA, reason)


class PiiRejected(StateError):
    def __init__(self, reason: str) -> None:
        super().__init__(ErrorCode.E_PII_FAIL, reason)
