"""Plugin contract types shared by all lifecycle plugins (design.md §11)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

from contracts.errors import ErrorCode


@dataclass(frozen=True)
class HookContext:
    request_id: str
    tenant_id: str
    user_id: str
    text: str


@dataclass(frozen=True)
class Finding:
    """What was found, never the value itself (NG-5: no raw PII in logs or storage)."""

    kind: str
    count: int


@dataclass
class PreExecResult:
    text: str
    findings: list[Finding] = field(default_factory=list)


class PluginRejection(Exception):  # noqa: N818 - a domain signal, not an error class
    """Raised by a plugin to reject the request. ``rule_ids`` are for audit logs only."""

    def __init__(self, code: ErrorCode, rule_ids: list[str] | None = None) -> None:
        super().__init__(code.value)
        self.code = code
        self.rule_ids = rule_ids or []


@dataclass(frozen=True)
class SecurityEvent:
    """A security-relevant decision, for the Security Audit Log (Gate 2, failure path F1)."""

    kind: str  # "rejected" | "plugin_failed_closed" | "plugin_toggled"
    request_id: str
    tenant_id: str
    plugin: str
    code: str
    rule_ids: tuple[str, ...] = ()


class SecurityAuditSink(Protocol):
    """Milestone 3 supplies the hash-chained implementation (design FR-15, Gate 13)."""

    def record(self, event: SecurityEvent) -> None: ...


class LoggingAuditSink:
    """Default sink: a structured log line. Contains ids and rule names, never input text."""

    def __init__(self) -> None:
        self._log = logging.getLogger("audit.security")

    def record(self, event: SecurityEvent) -> None:
        self._log.warning(
            "security_event",
            extra={
                "event_kind": event.kind,
                "request": event.request_id,
                "tenant": event.tenant_id,
                "plugin": event.plugin,
                "code": event.code,
                "rules": ",".join(event.rule_ids),
            },
        )
