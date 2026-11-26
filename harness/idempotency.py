"""Idempotency store (design.md §8.2: a repeated key returns the stored result, no re-execution).

Keys are scoped by tenant, so one tenant can never read or collide with another tenant's stored
result. In-memory and per-process: with several API workers a replay can land on a worker that has
not seen the key (known limitation; a Redis-backed store is the planned replacement).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID


class KeyReuseMismatch(Exception):  # noqa: N818 - a domain signal
    """The key was seen before with different arguments."""


@dataclass
class _Entry:
    args_hash: str
    stored_at: float
    result: dict[str, Any] | None = None
    future: asyncio.Future[dict[str, Any]] | None = None


class IdempotencyStore(Protocol):
    async def run(
        self,
        tenant_id: str,
        key: UUID,
        args_hash: str,
        execute: Callable[[], Awaitable[dict[str, Any]]],
    ) -> tuple[dict[str, Any], bool]:
        """Return ``(result, replayed)``. Failures are not stored, so a retry re-executes."""


class InMemoryIdempotencyStore:
    def __init__(
        self,
        ttl_s: float = 600.0,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_s
        self._max = max_entries
        self._clock = clock
        self._entries: dict[tuple[str, UUID], _Entry] = {}

    def _evict(self) -> None:
        now = self._clock()
        for k in [
            k
            for k, e in self._entries.items()
            if e.future is None and now - e.stored_at > self._ttl
        ]:
            del self._entries[k]
        while len(self._entries) >= self._max:  # oldest settled entry first
            settled = [k for k, e in self._entries.items() if e.future is None]
            if not settled:
                break
            del self._entries[min(settled, key=lambda k: self._entries[k].stored_at)]

    async def run(self, tenant_id, key, args_hash, execute):  # type: ignore[no-untyped-def]
        self._evict()
        slot = (tenant_id, key)
        entry = self._entries.get(slot)
        if entry is not None:
            if entry.args_hash != args_hash:
                raise KeyReuseMismatch
            if entry.result is not None:
                return entry.result, True
            if entry.future is None:  # unreachable: an entry has a result or a pending future
                raise RuntimeError("idempotency entry has neither result nor future")
            return await asyncio.shield(entry.future), True  # concurrent duplicate waits
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._entries[slot] = _Entry(args_hash, self._clock(), future=future)
        try:
            result = await execute()
        except BaseException as exc:
            del self._entries[slot]
            future.set_exception(exc)
            future.exception()  # mark retrieved: no "never retrieved" warning when nobody waits
            raise
        self._entries[slot] = _Entry(args_hash, self._clock(), result=result)
        future.set_result(result)
        return result, False
