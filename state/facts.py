"""Session facts (design.md §6.3). Writes containing detectable PII or credentials are rejected.

Postgres is the source of truth. Redis holds a short-lived per-tenant read cache; if Redis is
unavailable reads fall through to Postgres (design FMEA row 1, ADR-014).
"""

from __future__ import annotations

import json
import logging
from uuid import UUID

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import Engine, text

from contracts.tools import SessionFact
from state.db import check_tenant, tenant_tx
from state.errors import PiiRejected, SchemaRejected
from state.guards import find_pii, has_secret
from state.keys import tenant_key

log = logging.getLogger("state.facts")
CACHE_TTL_S = 900


def _screen(label: str, value: str) -> None:
    kinds = find_pii(value)
    if kinds:
        raise PiiRejected(f"pii_detected_in_{label}")  # kinds/values are never echoed or logged
    if has_secret(value):
        raise PiiRejected(f"secret_detected_in_{label}")


def put_fact(engine: Engine, redis: Redis | None, fact: SessionFact) -> None:
    check_tenant(fact.tenant_id)
    if not 1 <= len(fact.key) <= 128 or len(fact.value) > 4000:
        raise SchemaRejected("fact_size")
    _screen("key", fact.key)
    _screen("value", fact.value)
    with tenant_tx(engine, fact.tenant_id) as conn:
        conn.execute(
            text(
                "INSERT INTO session_facts (tenant_id, session_id, key, value, verified_at) "
                "VALUES (:t, :s, :k, :v, :at) "
                "ON CONFLICT (tenant_id, session_id, key) "
                "DO UPDATE SET value = EXCLUDED.value, verified_at = EXCLUDED.verified_at"
            ),
            {
                "t": fact.tenant_id,
                "s": fact.session_id,
                "k": fact.key,
                "v": fact.value,
                "at": fact.verified_at,
            },
        )
    _cache_drop(redis, fact.tenant_id, fact.session_id)


def get_facts(
    engine: Engine,
    redis: Redis | None,
    tenant_id: str,
    session_id: UUID,
    key: str | None = None,
) -> list[SessionFact]:
    check_tenant(tenant_id)
    facts = _cache_get(redis, tenant_id, session_id)
    if facts is None:
        with tenant_tx(engine, tenant_id) as conn:
            rows = conn.execute(
                text(
                    "SELECT tenant_id, session_id, key, value, verified_at FROM session_facts "
                    "WHERE tenant_id = :t AND session_id = :s ORDER BY key"
                ),
                {"t": tenant_id, "s": session_id},
            ).all()
        facts = [
            SessionFact.model_construct(
                session_id=r.session_id,
                tenant_id=r.tenant_id,
                key=r.key,
                value=r.value,
                verified_at=r.verified_at,
            )
            for r in rows
        ]
        _cache_put(redis, tenant_id, session_id, facts)
    return [f for f in facts if key is None or f.key == key]


def _ck(tenant_id: str, session_id: UUID) -> str:
    return tenant_key(tenant_id, "facts", session_id)


def _cache_get(redis: Redis | None, tenant_id: str, session_id: UUID) -> list[SessionFact] | None:
    if redis is None:
        return None
    try:
        raw = redis.get(_ck(tenant_id, session_id))
        if raw is None:
            return None
        items = json.loads(raw)
        # Defence in depth: a cached entry must belong to the requesting tenant.
        if any(i["tenant_id"] != tenant_id for i in items):
            redis.delete(_ck(tenant_id, session_id))
            return None
        return [SessionFact.model_validate_json(json.dumps(i)) for i in items]
    except (RedisError, ValueError, KeyError):
        log.warning("cache_read_failed")
        return None


def _cache_put(redis: Redis | None, tenant_id: str, session_id: UUID, facts: list[SessionFact]):
    if redis is None:
        return
    try:
        payload = json.dumps([json.loads(f.model_dump_json()) for f in facts])
        redis.set(_ck(tenant_id, session_id), payload, ex=CACHE_TTL_S)
    except RedisError:
        log.warning("cache_write_failed")


def _cache_drop(redis: Redis | None, tenant_id: str, session_id: UUID) -> None:
    if redis is None:
        return
    try:
        redis.delete(_ck(tenant_id, session_id))
    except RedisError:
        log.warning("cache_invalidate_failed")
