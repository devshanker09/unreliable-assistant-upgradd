"""Tenant isolation verified with concurrent cross-tenant probes (application level AND RLS)."""

from __future__ import annotations

import random
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import text

from contracts.tools import SessionFact
from state import approvals, facts
from state.audit import append_event
from state.db import tenant_tx

pytestmark = pytest.mark.pg


def fact(t, sid, key, value):
    return SessionFact.model_construct(
        session_id=sid, tenant_id=t, key=key, value=value, verified_at=datetime.now(UTC)
    )


def test_concurrent_cross_tenant_probes_never_leak(engine, redis_client, tenants):
    """Every tenant writes while every other tenant probes its ids/sessions, all at once."""
    sessions = {t: uuid4() for t in tenants}
    appr: dict[str, str] = {}
    leaks: list[str] = []

    def writer(t):
        for i in range(8):
            facts.put_fact(
                engine, redis_client, fact(t, sessions[t], f"k{i}", f"secret-of-{t}-{i}")
            )
            append_event(engine, t, "tenant.event", {"subject_digest": f"{i:064x}"})
        appr[t] = str(approvals.create_approval(engine, t, "tool_x", "a" * 64).approval_id)

    with ThreadPoolExecutor(len(tenants)) as ex:
        list(ex.map(writer, tenants))

    def prober(args):
        me, other = args
        # 1. read the other tenant's session as me, through the API (cache + DB)
        for _ in facts.get_facts(engine, redis_client, me, sessions[other]):
            leaks.append(f"{me} read fact of {other}")
        # 2. fetch the other tenant's approval id as me
        if approvals.get_approval(engine, me, __import__("uuid").UUID(appr[other])) is not None:
            leaks.append(f"{me} read approval of {other}")
        # 3. my own data must still be readable (isolation is not "return nothing")
        mine = facts.get_facts(engine, redis_client, me, sessions[me])
        if len(mine) != 8 or any(f.tenant_id != me or other in f.value for f in mine):
            leaks.append(f"{me} own read wrong")
        # 4. raw SQL under MY binding that deliberately asks for the OTHER tenant (RLS only)
        with tenant_tx(engine, me) as c:
            for tbl in ("session_facts", "audit_events", "audit_heads", "approvals"):
                n = c.execute(
                    text(f"SELECT count(*) FROM {tbl} WHERE tenant_id = :o"), {"o": other}
                ).scalar()
                if n:
                    leaks.append(f"{me} saw {n} {tbl} rows of {other}")
            # SELECT without any tenant filter must still return only my rows
            tenants_seen = {
                r[0] for r in c.execute(text("SELECT DISTINCT tenant_id FROM session_facts"))
            }
            if tenants_seen != {me}:
                leaks.append(f"{me} unfiltered select saw {tenants_seen}")
        # 5. try to WRITE as the other tenant under my binding: must be blocked by RLS
        try:
            with tenant_tx(engine, me) as c:
                c.execute(
                    text("INSERT INTO session_facts VALUES (:o, gen_random_uuid(), 'x','y',now())"),
                    {"o": other},
                )
            leaks.append(f"{me} wrote a row for {other}")
        except Exception as exc:
            if "row-level security" not in str(exc):
                leaks.append(f"unexpected error {type(exc).__name__}")
        # 6. try to UPDATE the other tenant's rows: matches zero rows
        with tenant_tx(engine, me) as c:
            n = c.execute(
                text("UPDATE session_facts SET value='pwned' WHERE tenant_id=:o"), {"o": other}
            ).rowcount
            if n:
                leaks.append(f"{me} updated {n} rows of {other}")

    pairs = [(a, b) for a in tenants for b in tenants if a != b] * 3
    random.Random(7).shuffle(pairs)
    with ThreadPoolExecutor(24) as ex:
        list(ex.map(prober, pairs))
    assert leaks == []

    # the victims' data is intact after the attack
    for t in tenants:
        assert [f.value for f in facts.get_facts(engine, None, t, sessions[t])][0].startswith(
            "secret-of-"
        )


def test_pooled_connection_never_carries_a_previous_tenant_binding(engine, tenants):
    """With a single pooled connection reused, an unbound transaction must see nothing."""
    a = tenants[0]
    facts.put_fact(engine, None, fact(a, uuid4(), "k", "v"))
    with tenant_tx(engine, a) as c:
        assert c.execute(text("SELECT count(*) FROM session_facts")).scalar() >= 1
    for _ in range(50):  # reuse pooled connections after tenant transactions
        with engine.begin() as c:
            assert c.execute(text("SELECT count(*) FROM session_facts")).scalar() == 0


def test_cache_poisoning_across_tenants_is_ignored(engine, redis_client, tenants):
    """A cache entry planted under tenant A's key but carrying B's tenant_id is discarded."""
    from state.keys import tenant_key

    a, b = tenants[0], tenants[1]
    sid = uuid4()
    facts.put_fact(engine, None, fact(a, sid, "k", "legit"))
    evil = (
        '[{"session_id":"%s","tenant_id":"%s","key":"k","value":"stolen","verified_at":"2026-01-01T00:00:00Z"}]'
        % (sid, b)
    )
    redis_client.set(tenant_key(a, "facts", sid), evil, ex=30)
    got = facts.get_facts(engine, redis_client, a, sid)
    assert [f.value for f in got] == ["legit"]


def test_redis_keys_are_namespaced_per_tenant(engine, redis_client, tenants):
    a, b = tenants[0], tenants[1]
    sid = uuid4()
    facts.put_fact(engine, redis_client, fact(a, sid, "k", "va"))
    facts.get_facts(engine, redis_client, a, sid)  # fills cache
    assert redis_client.exists(f"t:{a}:facts:{sid}") == 1
    assert redis_client.exists(f"t:{b}:facts:{sid}") == 0
    assert facts.get_facts(engine, redis_client, b, sid) == []  # same session id, other tenant


def test_reserved_system_tenant_not_usable_by_tenant_apis(engine):
    from state.errors import TenantScopeError

    with pytest.raises(TenantScopeError):
        facts.get_facts(engine, None, "_system", uuid4())
    with pytest.raises(TenantScopeError):
        approvals.get_approval(engine, "_system", uuid4())
    with pytest.raises(TenantScopeError):
        facts.put_fact(engine, None, fact("_system", uuid4(), "k", "v"))
