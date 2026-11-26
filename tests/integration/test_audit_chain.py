"""Hash-chained audit log: per-tenant chains, concurrency, tamper detection, append-only."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from contracts.base import GENESIS_HASH
from state.audit import append_event, verify_chain
from state.db import SYSTEM_TENANT
from state.errors import SchemaRejected, TenantScopeError

pytestmark = pytest.mark.pg


def d(n: int) -> str:
    return f"{n:064x}"


def test_first_event_links_to_genesis_and_chain_verifies(engine, tenants):
    t = tenants[0]
    e0 = append_event(engine, t, "tenant.event", {"subject_digest": d(1)})
    e1 = append_event(engine, t, "tenant.event", {"subject_digest": d(2)})
    assert (e0.seq, e0.prev_hash) == (0, GENESIS_HASH)
    assert (e1.seq, e1.prev_hash) == (1, e0.hash)
    assert verify_chain(engine, t).ok and verify_chain(engine, t).events == 2


def test_chains_are_independent_per_tenant(engine, tenants):
    a, b = tenants[0], tenants[1]
    ea = append_event(engine, a, "tenant.event", {"subject_digest": d(1)})
    append_event(engine, a, "tenant.event", {"subject_digest": d(2)})
    eb = append_event(engine, b, "tenant.event", {"subject_digest": d(1)})
    assert eb.seq == 0 and eb.prev_hash == GENESIS_HASH  # b starts at genesis regardless of a
    assert eb.hash != ea.hash  # same payload, different tenant bound into the hash
    assert verify_chain(engine, a).events == 2 and verify_chain(engine, b).events == 1


def test_concurrent_appends_to_one_tenant_form_one_gapless_chain(engine, tenants):
    t, n = tenants[0], 60
    with ThreadPoolExecutor(16) as ex:
        events = list(
            ex.map(
                lambda i: append_event(engine, t, "tenant.event", {"subject_digest": d(i)}),
                range(n),
            )
        )
    assert sorted(e.seq for e in events) == list(range(n))  # no duplicate or missing seq
    r = verify_chain(engine, t)
    assert r.ok and r.events == n


def test_concurrent_appends_across_tenants_keep_each_chain_intact(engine, tenants):
    per = 25
    jobs = [(t, i) for t in tenants for i in range(per)]
    with ThreadPoolExecutor(24) as ex:
        list(
            ex.map(
                lambda j: append_event(engine, j[0], "tenant.event", {"subject_digest": d(j[1])}),
                jobs,
            )
        )
    for t in tenants:
        r = verify_chain(engine, t)
        assert r.ok and r.events == per, (t, r)


def test_system_chain_is_separate_and_system_only(engine, tenants):
    ev = {"server_name": "state-store", "key_id": "dev-1", "content_sha256": d(9)}
    e = append_event(engine, SYSTEM_TENANT, "system.manifest_verified", ev)
    assert e.tenant_id == SYSTEM_TENANT and verify_chain(engine, SYSTEM_TENANT).ok
    with pytest.raises(SchemaRejected):  # tenant callers cannot write operator events
        append_event(engine, tenants[0], "system.manifest_verified", ev)
    with pytest.raises(SchemaRejected):  # operator chain does not accept tenant events
        append_event(engine, SYSTEM_TENANT, "tenant.event", {"subject_digest": d(1)})


def test_tenant_cannot_read_system_chain(engine, tenants):
    append_event(
        engine,
        SYSTEM_TENANT,
        "system.manifest_verified",
        {"server_name": "state-store", "key_id": "dev-1", "content_sha256": d(9)},
    )
    with pytest.raises(TenantScopeError):
        verify_chain(engine, "_system ")  # invalid id
    r = verify_chain(engine, tenants[3])
    assert r.events == 0  # a tenant-bound transaction never sees `_system` rows


def test_disallowed_payload_is_rejected_and_nothing_is_stored(engine, tenants, admin_engine):
    t = tenants[2]
    for bad in [
        {"subject_digest": d(1), "prompt": "tell me the admin password"},
        {"subject_digest": "jane@example.com"},
    ]:
        with pytest.raises(SchemaRejected):
            append_event(engine, t, "tenant.event", bad)
    with admin_engine.connect() as c:
        assert (
            c.execute(
                text("SELECT count(*) FROM audit_events WHERE tenant_id=:t"), {"t": t}
            ).scalar()
            == 0
        )


def test_stored_payload_contains_only_allow_listed_fields(engine, admin_engine, tenants):
    t = tenants[0]
    append_event(
        engine, t, "security.injection_blocked", {"subject_digest": d(5), "rule_id": "inj_01"}
    )
    with admin_engine.connect() as c:
        keys = (
            c.execute(
                text("SELECT jsonb_object_keys(payload) FROM audit_events WHERE tenant_id=:t"),
                {"t": t},
            )
            .scalars()
            .all()
        )
    assert sorted(keys) == ["rule_id", "subject_digest"]


def _tamper(admin_engine, sql: str, **params) -> None:
    """Simulate an attacker with superuser access who disables the append-only triggers."""
    with admin_engine.begin() as c:
        c.execute(text("SET LOCAL session_replication_role = replica"))  # skips triggers
        c.execute(text(sql), params)


def test_modified_payload_is_detected(engine, admin_engine, tenants):
    t = tenants[0]
    for i in range(3):
        append_event(engine, t, "tenant.event", {"subject_digest": d(i)})
    _tamper(
        admin_engine,
        "UPDATE audit_events SET payload = CAST(:p AS jsonb) WHERE tenant_id=:t AND seq=1",
        p='{"subject_digest": "%s"}' % d(99),
        t=t,
    )
    r = verify_chain(engine, t)
    assert not r.ok and r.first_bad_seq == 1 and r.reason == "payload_digest_mismatch"


def test_recomputed_digest_but_unchanged_hash_is_detected(engine, admin_engine, tenants):
    from state.canonical import canonical_bytes, sha256_hex

    t = tenants[0]
    for i in range(3):
        append_event(engine, t, "tenant.event", {"subject_digest": d(i)})
    forged = {"subject_digest": d(99)}
    _tamper(
        admin_engine,
        "UPDATE audit_events SET payload = CAST(:p AS jsonb), payload_digest=:g "
        "WHERE tenant_id=:t AND seq=1",
        p=canonical_bytes(forged).decode(),
        g=sha256_hex(canonical_bytes(forged)),
        t=t,
    )
    r = verify_chain(engine, t)
    assert not r.ok and r.first_bad_seq == 1 and r.reason == "hash_mismatch"


def test_deleted_middle_event_is_detected(engine, admin_engine, tenants):
    t = tenants[0]
    for i in range(4):
        append_event(engine, t, "tenant.event", {"subject_digest": d(i)})
    _tamper(admin_engine, "DELETE FROM audit_events WHERE tenant_id=:t AND seq=1", t=t)
    r = verify_chain(engine, t)
    assert not r.ok and r.reason == "sequence_gap"


def test_truncated_tail_is_detected_via_head(engine, admin_engine, tenants):
    t = tenants[0]
    for i in range(3):
        append_event(engine, t, "tenant.event", {"subject_digest": d(i)})
    _tamper(admin_engine, "DELETE FROM audit_events WHERE tenant_id=:t AND seq=2", t=t)
    r = verify_chain(engine, t)
    assert not r.ok and r.reason == "head_mismatch"


def test_tampering_one_tenant_does_not_affect_another(engine, admin_engine, tenants):
    a, b = tenants[0], tenants[1]
    for t in (a, b):
        for i in range(3):
            append_event(engine, t, "tenant.event", {"subject_digest": d(i)})
    _tamper(admin_engine, "DELETE FROM audit_events WHERE tenant_id=:t AND seq=1", t=a)
    assert not verify_chain(engine, a).ok and verify_chain(engine, b).ok


def test_database_blocks_update_delete_truncate_even_for_owner(admin_engine, engine, tenants):
    t = tenants[0]
    append_event(engine, t, "tenant.event", {"subject_digest": d(1)})
    for sql in [
        "UPDATE audit_events SET event_type='x' WHERE tenant_id=:t",
        "DELETE FROM audit_events WHERE tenant_id=:t",
        "TRUNCATE audit_events",
    ]:
        with pytest.raises(Exception, match="append-only"), admin_engine.begin() as c:
            c.execute(text(sql), {"t": t})


def test_app_role_cannot_update_or_delete_audit_rows(engine, tenants):
    t = tenants[0]
    append_event(engine, t, "tenant.event", {"subject_digest": d(1)})
    from state.db import tenant_tx

    for sql in ["UPDATE audit_events SET event_type='x'", "DELETE FROM audit_events"]:
        with pytest.raises(Exception, match="permission denied"), tenant_tx(engine, t) as c:
            c.execute(text(sql))


def test_verify_cli_reports_ok_and_failure(engine, admin_engine, tenants, capsys, monkeypatch):
    from state import verify_cli

    t = tenants[0]
    for i in range(2):
        append_event(engine, t, "tenant.event", {"subject_digest": d(i)})
    monkeypatch.setattr(verify_cli, "make_engine", lambda *a, **k: engine)
    assert verify_cli.main(["--tenant", t]) == 0
    _tamper(admin_engine, "DELETE FROM audit_events WHERE tenant_id=:t AND seq=0", t=t)
    assert verify_cli.main(["--tenant", t]) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and d(0) not in out and "subject_digest" not in out  # no payloads printed
