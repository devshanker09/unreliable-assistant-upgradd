"""End to end: the real server process over stdio, real ONNX models, real signed manifest.

Skipped when the model files are absent. Uses a throwaway database and index directory; the
RAG_TIMEOUT_MS override below is DEVELOPMENT ONLY (this CPU host cannot meet the 150 ms design
deadline with these models; see the benchmark artifact).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sqlalchemy import text
from tokenizers import Tokenizer

from api.config import Settings
from retrieval.ingest import ingest_tenant
from retrieval.models_onnx import OnnxBiEncoder

ROOT = Path(__file__).resolve().parents[2]
MODELS = Settings(_env_file=None).models_dir
pytestmark = [
    pytest.mark.pg,
    pytest.mark.skipif(
        not (MODELS / "bge-reranker-v2-m3" / "onnx" / "model.fp16.onnx").is_file(),
        reason="models not downloaded",
    ),
]


@pytest.fixture(scope="module")
def env(migrated, admin_engine, tmp_path_factory):
    _, app_url, _ = migrated
    ix = tmp_path_factory.mktemp("real-ix")
    emb = OnnxBiEncoder(MODELS, "fp16")
    tok = Tokenizer.from_file(str(MODELS / "bge-large-en-v1.5" / "tokenizer.json"))
    for t in ("acme-demo", "globex-demo"):
        ingest_tenant(t, ROOT / "corpus" / t, emb, tok, ix, admin_engine)
    base = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG"}}
    return {
        **base,
        "DATABASE_URL": app_url.render_as_string(hide_password=False),
        "INDEXES_DIR": str(ix),
        "MODELS_DIR": str(MODELS),
        "RAG_TIMEOUT_MS": "60000",
        "ENV": "dev",
        "ONNX_PRECISION": "fp16",
    }


def run_session(env, fn):
    params = StdioServerParameters(
        command=sys.executable, args=["mcp_servers/rag_server.py"], env=env, cwd=str(ROOT)
    )

    async def go():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), 120)
            return await fn(s)

    return asyncio.run(go())


def test_real_stdio_retrieval_cross_tenant_and_abstention(env):
    def a(tenant, q):
        return {"query": q, "tenant_id": tenant, "request_id": str(uuid4())}

    async def fn(s):
        tools = sorted(t.name for t in (await s.list_tools()).tools)
        ok = await s.call_tool(
            "hybrid_retrieve", a("acme-demo", "When is the Cloudbox maintenance window?")
        )
        other = await s.call_tool(
            "hybrid_retrieve", a("globex-demo", "When is the Cloudbox maintenance window?")
        )
        oos = await s.call_tool("hybrid_retrieve", a("acme-demo", "What is the capital of France?"))
        unk = await s.call_tool("hybrid_retrieve", a("nobody", "maintenance"))
        return tools, ok, other, oos, unk

    tools, ok, other, oos, unk = run_session(env, fn)
    assert tools == ["hybrid_retrieve"]
    out = json.loads(ok.content[0].text)
    assert not out["abstain"] and out["chunks"][0]["source_id"] == "acme-demo.maintenance"
    assert out["chunks"][0]["rerank_score"] > 0.42 and "Sundays" in out["chunks"][0]["text"]
    # another tenant asking about acme's product never sees acme documents
    o2 = json.loads(other.content[0].text)
    assert all(c["source_id"].startswith("globex-demo.") for c in o2["chunks"])
    assert "Sundays" not in json.dumps(o2) and "ZXACME7741" not in json.dumps(o2)
    assert json.loads(oos.content[0].text)["abstain"] is True
    assert unk.isError and "E_RBAC" in unk.content[0].text


def test_server_start_is_audited_in_the_system_chain(env, migrated, admin_engine):
    run_session(env, lambda s: s.list_tools())
    with admin_engine.connect() as c:
        n = c.execute(
            text(
                "SELECT count(*) FROM audit_events WHERE tenant_id='_system' AND "
                "event_type='system.manifest_verified' AND payload->>'server_name'='hybrid-rag'"
            )
        ).scalar()
    assert n >= 1


def test_manifest_failure_stops_the_server_before_serving(env, admin_engine):
    """ENV=prod rejects the dev signing key: exit 78, no MCP session, rejection audited."""
    p = subprocess.run(
        [sys.executable, "mcp_servers/rag_server.py"],
        cwd=ROOT,
        env={**env, "ENV": "prod"},
        input=b"",
        capture_output=True,
        timeout=120,
    )
    assert p.returncode == 78
    assert b'"jsonrpc"' not in p.stdout  # nothing was served on stdout
    with admin_engine.connect() as c:
        row = c.execute(
            text(
                "SELECT payload FROM audit_events WHERE tenant_id='_system' AND "
                "event_type='system.manifest_rejected' AND payload->>'server_name'='hybrid-rag' "
                "ORDER BY seq DESC LIMIT 1"
            )
        ).one()
    assert row.payload["reason"] == "dev_key_in_prod"
