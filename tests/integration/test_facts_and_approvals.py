from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text

from contracts.tools import SessionFact
from state import approvals, facts
from state.db import tenant_tx
from state.errors import PiiRejected, SchemaRejected

pytestmark = pytest.mark.pg


def fact(t, sid, key="k", value="v"):
    return SessionFact.model_construct(
        session_id=sid, tenant_id=t, key=key, value=value, verified_at=datetime.now(UTC)
    )


@pytest.mark.parametrize(
    "value",
    [
        "reach me at jane.doe@example.com",
        "my number is +1 415 555 0132",
        "SSN 123-45-6789",
        "john at example dot com",
        "key sk-abcdefghijklmnop1234",
        "password=hunter2hunter2",
        "x" * 25_000,
    ],
)
def test_pii_and_secrets_in_value_are_rejected_and_not_stored(engine, tenants, value):
    sid = uuid4()
    with pytest.raises((PiiRejected, SchemaRejected)):
        facts.put_fact(engine, None, fact(tenants[0], sid, value=value))
    assert facts.get_facts(engine, None, tenants[0], sid) == []


def test_pii_in_key_is_rejected(engine, tenants):
    with pytest.raises(PiiRejected):
        facts.put_fact(engine, None, fact(tenants[0], uuid4(), key="jane@example.com"))


def test_rejection_reason_does_not_echo_the_value(engine, tenants):
    with pytest.raises(PiiRejected) as ei:
        facts.put_fact(engine, None, fact(tenants[0], uuid4(), value="mail jane.doe@example.com"))
    assert "jane" not in str(ei.value) and "example.com" not in ei.value.reason


def test_clean_fact_roundtrip_and_upsert(engine, redis_client, tenants):
    t, sid = tenants[0], uuid4()
    facts.put_fact(engine, redis_client, fact(t, sid, "tier", "Enterprise"))
    facts.put_fact(engine, redis_client, fact(t, sid, "tier", "Business"))  # upsert + invalidate
    assert [(f.key, f.value) for f in facts.get_facts(engine, redis_client, t, sid)] == [
        ("tier", "Business")
    ]
    assert facts.get_facts(engine, redis_client, t, sid, key="nope") == []


def test_reads_fall_back_to_postgres_when_redis_is_down(engine, tenants):
    from redis import Redis

    dead = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    t, sid = tenants[0], uuid4()
    facts.put_fact(engine, dead, fact(t, sid, "k", "v"))  # cache invalidation failure is non-fatal
    assert [f.value for f in facts.get_facts(engine, dead, t, sid)] == ["v"]
    with pytest.raises(RedisConnectionError):
        dead.ping()


def test_approval_lifecycle_is_one_way_and_audited(engine, tenants):
    from state.audit import verify_chain

    t = tenants[0]
    rec = approvals.create_approval(engine, t, "tool_x", "b" * 64)
    assert rec.status == "PENDING_APPROVAL" and rec.decided_at is None
    done = approvals.decide_approval(engine, t, rec.approval_id, "APPROVED", "reviewer-1")
    assert done.status == "APPROVED" and done.decided_by == "reviewer-1"
    with pytest.raises(SchemaRejected):  # cannot decide twice
        approvals.decide_approval(engine, t, rec.approval_id, "REJECTED", "reviewer-2")
    assert approvals.get_approval(engine, t, rec.approval_id).status == "APPROVED"
    r = verify_chain(engine, t)
    assert r.ok and r.events == 2  # approval.created + approval.decided


def test_concurrent_decisions_exactly_one_wins(engine, tenants):
    from concurrent.futures import ThreadPoolExecutor

    t = tenants[0]
    rec = approvals.create_approval(engine, t, "tool_x", "c" * 64)

    def decide(i):
        try:
            approvals.decide_approval(engine, t, rec.approval_id, "APPROVED", f"r{i}")
            return True
        except SchemaRejected:
            return False

    with ThreadPoolExecutor(12) as ex:
        results = list(ex.map(decide, range(12)))
    assert results.count(True) == 1


def test_other_tenant_cannot_decide_or_see_approval(engine, tenants):
    a, b = tenants[0], tenants[1]
    rec = approvals.create_approval(engine, a, "tool_x", "d" * 64)
    assert approvals.get_approval(engine, b, rec.approval_id) is None
    with pytest.raises(SchemaRejected):
        approvals.decide_approval(engine, b, rec.approval_id, "APPROVED", "mallory")
    assert approvals.get_approval(engine, a, rec.approval_id).status == "PENDING_APPROVAL"


def test_db_constraints_reject_invalid_rows(engine, tenants):
    with pytest.raises(Exception, match="check constraint"), tenant_tx(engine, tenants[0]) as c:
        c.execute(
            text(
                "INSERT INTO approvals VALUES (gen_random_uuid(), :t, 'x', :h, 'APPROVED', "
                "now(), NULL, NULL)"
            ),
            {"t": tenants[0], "h": "e" * 64},
        )
