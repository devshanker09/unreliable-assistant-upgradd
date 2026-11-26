"""Sliding window of the last 3 ReAct turns (design.md §9), tenant-scoped.

``InMemoryWindow`` is the RAM implementation; ``RedisWindow`` stores each tenant+session window
under ``t:{tenant}:window:{session}`` (state.keys) with a TTL. Only compressed observation strings
are held, never raw documents.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from redis import Redis

from state.keys import tenant_key

WINDOW_TURNS = 3
WINDOW_TTL_S = 900


@dataclass(frozen=True)
class Turn:
    action: str  # compact description, e.g. "hybrid_retrieve"
    observation: str  # compressed (<= 180 tokens)


class WindowStore(Protocol):
    def append(self, tenant_id: str, session_id: UUID, turn: Turn) -> None: ...
    def turns(self, tenant_id: str, session_id: UUID) -> list[Turn]: ...


class InMemoryWindow:
    def __init__(self, size: int = WINDOW_TURNS) -> None:
        self._size = size
        self._data: dict[tuple[str, UUID], deque[Turn]] = {}

    def append(self, tenant_id: str, session_id: UUID, turn: Turn) -> None:
        self._data.setdefault((tenant_id, session_id), deque(maxlen=self._size)).append(turn)

    def turns(self, tenant_id: str, session_id: UUID) -> list[Turn]:
        return list(self._data.get((tenant_id, session_id), ()))


class RedisWindow:
    def __init__(self, redis: Redis, size: int = WINDOW_TURNS, ttl_s: int = WINDOW_TTL_S) -> None:
        self._r, self._size, self._ttl = redis, size, ttl_s

    def append(self, tenant_id: str, session_id: UUID, turn: Turn) -> None:
        key = tenant_key(tenant_id, "window", session_id)
        pipe = self._r.pipeline()
        pipe.rpush(key, json.dumps({"a": turn.action, "o": turn.observation}))
        pipe.ltrim(key, -self._size, -1)
        pipe.expire(key, self._ttl)
        pipe.execute()

    def turns(self, tenant_id: str, session_id: UUID) -> list[Turn]:
        raw = self._r.lrange(tenant_key(tenant_id, "window", session_id), 0, -1)
        return [Turn(d["a"], d["o"]) for d in (json.loads(x) for x in raw)]
