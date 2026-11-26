"""Idempotent circuit breaker (design.md §10.1, Blueprint Gate 9.1), stage TOOL_DISPATCH.

Trips when the same ``(tenant, tool_name, canonical_args_hash)`` fails ``max_identical_calls``
(default 2) times; further identical calls are rejected with ``E_BREAKER_OPEN`` (HALTED_BREAKER)
until the cooldown passes. An MCP timeout counts as a failure. A success resets the count.

The tenant is part of the key (design deviation, stricter than §10.1): one tenant's failing call
must not halt, or reveal anything to, another tenant. The idempotency key is excluded from the
hash by the caller, otherwise identical retries would never match.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from contracts.errors import ErrorCode
from plugins.base import PluginRejection
from plugins.specs import hookimpl

DEFAULT_COOLDOWN_S = 30.0  # [R]: the design fixes the trip count, not the recovery time


@dataclass(frozen=True)
class DispatchContext:
    """What a TOOL_DISPATCH plugin sees: identifiers and a hash, never the arguments."""

    request_id: str
    tenant_id: str
    tool_name: str
    args_hash: str


class CircuitBreaker:
    failure_code = ErrorCode.E_BREAKER_OPEN

    def __init__(
        self,
        max_identical_calls: int = 2,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_identical_calls < 1:
            raise ValueError("max_identical_calls must be >= 1")
        self.max_identical_calls = max_identical_calls
        self._cooldown = cooldown_s
        self._clock = clock
        self._failures: dict[tuple[str, str, str], int] = {}
        self._opened_at: dict[tuple[str, str, str], float] = {}

    @staticmethod
    def _key(ctx: DispatchContext) -> tuple[str, str, str]:
        return (ctx.tenant_id, ctx.tool_name, ctx.args_hash)

    def is_open(self, ctx: DispatchContext) -> bool:
        key = self._key(ctx)
        opened = self._opened_at.get(key)
        if opened is None:
            return False
        if self._clock() - opened >= self._cooldown:  # cooldown over: start counting afresh
            self._opened_at.pop(key, None)
            self._failures.pop(key, None)
            return False
        return True

    @hookimpl
    def tool_dispatch(self, call: DispatchContext) -> None:
        if self.is_open(call):
            raise PluginRejection(ErrorCode.E_BREAKER_OPEN, [f"breaker:{call.tool_name}"])

    def record_failure(self, ctx: DispatchContext) -> bool:
        """Count a failure; return True when this one tripped the breaker."""
        key = self._key(ctx)
        self._failures[key] = self._failures.get(key, 0) + 1
        if self._failures[key] >= self.max_identical_calls and key not in self._opened_at:
            self._opened_at[key] = self._clock()
            return True
        return False

    def record_success(self, ctx: DispatchContext) -> None:
        key = self._key(ctx)
        self._failures.pop(key, None)
        self._opened_at.pop(key, None)
