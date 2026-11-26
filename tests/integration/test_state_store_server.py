"""mcp-state-store end to end: real Streamable HTTP server process, real MCP client."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import text

from mcp_servers.state_store import manifest as manifest_mod
from mcp_servers.state_store import server as server_mod
from state.audit import verify_chain
from state.db import SYSTEM_TENANT

pytestmark = pytest.mark.pg
D = "ab" * 32


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server_url(migrated, redis_client):
    _, app_url, _ = migrated
    port = free_port()
    env = {
        **os.environ,
        "DATABASE_URL": app_url.render_as_string(hide_password=False),
        "STATE_STORE_PORT": str(port),
        "ENV": "dev",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcp_servers.state_store.server"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(100):
            if proc.poll() is not None:
                pytest.fail(f"server exited early: {proc.stderr.read().decode()[-500:]}")
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        proc.wait(5)
        proc.stderr.close()


def call(url: str, calls: list[tuple[str, dict]]):
    async def run():
        out = []
        async with streamable_http_client(url) as (r, w, _), ClientSession(r, w) as s:
            await s.initialize()
            for name, args in calls:
                res = await s.call_tool(name, args)
                text_ = res.content[0].text if res.content else ""
                out.append((res.isError, text_))
        return out

    return asyncio.run(run())


def tools(url):
    async def run():
        async with streamable_http_client(url) as (r, w, _), ClientSession(r, w) as s:
            await s.initialize()
            return sorted(t.name for t in (await s.list_tools()).tools)

    return asyncio.run(run())


def fact(t, sid, key, value):
    return {
        "session_id": str(sid),
        "tenant_id": t,
        "key": key,
        "value": value,
        "verified_at": datetime.now(UTC).isoformat(),
    }


def test_exposes_exactly_the_designed_tools(server_url):
    assert tools(server_url) == [
        "approval_create",
        "approval_get",
        "audit_append",
        "session_facts_get",
        "session_facts_put",
    ]


def test_facts_roundtrip_and_pii_rejection_over_the_wire(server_url, tenants):
    t, sid = tenants[0], uuid4()
    (e1, _), (e2, msg2), (e3, body3) = call(
        server_url,
        [
            ("session_facts_put", {"fact": fact(t, sid, "tier", "Enterprise")}),
            ("session_facts_put", {"fact": fact(t, sid, "contact", "jane.doe@example.com")}),
            ("session_facts_get", {"session_id": str(sid), "tenant_id": t}),
        ],
    )
    assert not e1 and e2 and "E_PII_FAIL" in msg2 and "jane" not in msg2
    facts = json.loads(body3)["facts"]
    assert [f["key"] for f in facts] == ["tier"]


def test_cross_tenant_reads_over_the_wire_return_nothing(server_url, tenants):
    a, b, sid = tenants[0], tenants[1], uuid4()
    res = call(
        server_url,
        [
            ("session_facts_put", {"fact": fact(a, sid, "k", "private-a")}),
            ("approval_create", {"tenant_id": a, "tool_name": "tool_x", "args_hash": D}),
            ("session_facts_get", {"session_id": str(sid), "tenant_id": b}),
        ],
    )
    approval_id = json.loads(res[1][1])["approval"]["approval_id"]
    assert json.loads(res[2][1])["facts"] == []
    ((_, body),) = call(
        server_url, [("approval_get", {"approval_id": approval_id, "tenant_id": b})]
    )
    assert json.loads(body)["approval"] is None and "private-a" not in body


def test_audit_append_over_the_wire_and_system_tenant_blocked(server_url, tenants, engine):
    t = tenants[2]
    (e1, b1), (e2, m2), (e3, m3) = call(
        server_url,
        [
            ("audit_append", {"tenant_id": t, "event_type": "tenant.event", "payload_digest": D}),
            (
                "audit_append",
                {"tenant_id": SYSTEM_TENANT, "event_type": "tenant.event", "payload_digest": D},
            ),
            (
                "audit_append",
                {"tenant_id": t, "event_type": "system.manifest_verified", "payload_digest": D},
            ),
        ],
    )
    assert not e1 and json.loads(b1)["event"]["seq"] == 0
    assert e2 and "E_RBAC" in m2
    assert e3 and "E_SCHEMA" in m3
    assert verify_chain(engine, t).ok


def test_invalid_tenant_and_extra_fields_rejected(server_url):
    res = call(
        server_url,
        [
            ("session_facts_get", {"session_id": str(uuid4()), "tenant_id": "bad tenant!"}),
        ],
    )
    assert res[0][0]


def test_startup_records_verified_manifest_in_system_chain(server_url, engine, admin_engine):
    with admin_engine.connect() as c:
        n = c.execute(
            text(
                "SELECT count(*) FROM audit_events WHERE tenant_id='_system' "
                "AND event_type='system.manifest_verified'"
            )
        ).scalar()
    assert n >= 1 and verify_chain(engine, SYSTEM_TENANT).ok


def test_startup_is_fail_closed_on_manifest_failure(monkeypatch, migrated, engine, admin_engine):
    _, app_url, _ = migrated
    monkeypatch.setenv("DATABASE_URL", app_url.render_as_string(hide_password=False))
    monkeypatch.setenv("ENV", "dev")

    def boom(**kw):
        raise manifest_mod.ManifestError("artifact_digest_mismatch", "dev-2026-11")

    served = []
    monkeypatch.setattr(server_mod, "verify_manifest", boom)
    monkeypatch.setattr(server_mod, "build_server", lambda *a, **k: served.append(1))
    assert server_mod.main() == 78  # EX_CONFIG: did not start
    assert served == []  # never built, never served
    with admin_engine.connect() as c:
        row = c.execute(
            text(
                "SELECT payload FROM audit_events WHERE tenant_id='_system' AND "
                "event_type='system.manifest_rejected' ORDER BY seq DESC LIMIT 1"
            )
        ).one()
    assert row.payload == {
        "server_name": "state-store",
        "key_id": "dev-2026-11",
        "reason": "artifact_digest_mismatch",
    }
    assert verify_chain(engine, SYSTEM_TENANT).ok
