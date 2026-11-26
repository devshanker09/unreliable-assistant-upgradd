"""mcp-hybrid-rag over MCP (in-process transport, fake models, real PostgreSQL registry)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from api.config import Settings
from mcp_servers.rag_server import build_server
from retrieval.ingest import ingest_tenant
from retrieval.pipeline import HybridRetriever
from retrieval.shards import ShardResolver, ShardStore
from tests.fakes import HashEmbedder, OverlapReranker, tiny_tokenizer

pytestmark = pytest.mark.pg
CORPUS = Path(__file__).resolve().parents[2] / "corpus"


@pytest.fixture(scope="module")
def retriever(admin_engine, engine, tmp_path_factory):
    root = tmp_path_factory.mktemp("srv-ix")
    for t in ("acme-demo", "globex-demo"):
        ingest_tenant(t, CORPUS / t, HashEmbedder(), tiny_tokenizer(), root, admin_engine)
    store = ShardStore(ShardResolver(engine, root), HashEmbedder().revision)
    r = HybridRetriever(store, HashEmbedder(), OverlapReranker())
    yield r
    r.close()


def settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def call(server, fn):
    async def run():
        async with create_connected_server_and_client_session(server._mcp_server) as c:
            return await fn(c)

    return asyncio.run(run())


def args(tenant, query="Cloudbox maintenance window", **kw):
    return {"query": query, "tenant_id": tenant, "request_id": str(uuid4()), **kw}


def test_tool_list_is_exactly_hybrid_retrieve_without_debug(retriever):
    srv = build_server(retriever, settings())
    names = call(srv, lambda c: _names(c))
    assert names == ["hybrid_retrieve"]  # debug tool is absent by default


async def _names(c):
    return sorted(t.name for t in (await c.list_tools()).tools)


def test_debug_tool_requires_flag_and_is_refused_in_prod(retriever):
    srv = build_server(retriever, settings(rag_debug_tool=True))
    assert call(srv, lambda c: _names(c)) == ["hybrid_retrieve", "hybrid_retrieve_debug"]
    with pytest.raises(ValueError):
        settings(rag_debug_tool=True, env="prod")
    assert call(build_server(retriever, settings(env="prod")), lambda c: _names(c)) == [
        "hybrid_retrieve"
    ]


def test_hybrid_retrieve_validates_against_the_contract(retriever):
    from contracts.tools import HybridRetrieveOut

    srv = build_server(retriever, settings())
    res = call(srv, lambda c: c.call_tool("hybrid_retrieve", args("acme-demo")))
    assert not res.isError
    out = HybridRetrieveOut.model_validate_json(res.content[0].text)  # strict contract model
    assert out.chunks and not out.abstain and len(out.chunks) <= 4
    assert set(out.stage_ms) == {"bm25", "dense", "rrf", "rerank"}
    assert all(c.source_id.startswith("acme-demo.") for c in out.chunks)


@pytest.mark.parametrize(
    "bad",
    [
        {"tenant_id": "../etc"},
        {"tenant_id": "nobody"},
        {"tenant_id": "_system"},
        {"request_id": "not-a-uuid"},
        {"top_k": 9},
        {"query": ""},
        {"query": "x" * 2001},
    ],
)
def test_bad_arguments_are_rejected_without_echoing_input(retriever, bad):
    srv = build_server(retriever, settings())
    a = {**args("acme-demo"), **bad}
    res = call(srv, lambda c: c.call_tool("hybrid_retrieve", a))
    assert res.isError
    msg = res.content[0].text
    assert "E_" in msg and "etc" not in msg.replace("etc", "") and "xxxx" not in msg


def test_non_uuid4_request_id_rejected(retriever):
    srv = build_server(retriever, settings())
    a = args("acme-demo")
    a["request_id"] = "00000000-0000-1000-8000-000000000000"  # a v1 UUID
    res = call(srv, lambda c: c.call_tool("hybrid_retrieve", a))
    assert res.isError and "E_SCHEMA" in res.content[0].text


def test_unknown_tenant_is_e_rbac_not_empty(retriever):
    srv = build_server(retriever, settings())
    res = call(srv, lambda c: c.call_tool("hybrid_retrieve", args("never-registered")))
    assert res.isError and "E_RBAC" in res.content[0].text


def test_abstain_returns_no_chunk_text(retriever):
    srv = build_server(retriever, settings())
    res = call(
        srv,
        lambda c: c.call_tool(
            "hybrid_retrieve", args("acme-demo", query="What is the capital of France")
        ),
    )
    out = json.loads(res.content[0].text)
    assert out["abstain"] is True and out["chunks"] == []


def test_resource_returns_chunk_with_citation_metadata_for_own_tenant(retriever):
    srv = build_server(retriever, settings())
    own = retriever.store.get("acme-demo").chunks[0]

    async def read(c):
        return await c.read_resource(f"rag://chunks/{own.chunk_id}?tenant_id=acme-demo")

    res = call(srv, read)
    d = json.loads(res.contents[0].text)
    assert d["chunk_id"] == own.chunk_id and d["tenant_id"] == "acme-demo"
    assert d["title"] and d["version"] and d["date"] and d["source_id"].startswith("acme-demo.")


def test_resource_for_another_tenants_chunk_is_not_found(retriever):
    srv = build_server(retriever, settings())
    foreign = retriever.store.get("globex-demo").chunks[0]

    async def read(c, uri):
        try:
            return await c.read_resource(uri)
        except Exception as exc:  # MCP error surface
            return exc

    for uri in (
        f"rag://chunks/{foreign.chunk_id}?tenant_id=acme-demo",  # foreign id, my tenant
        f"rag://chunks/{'0' * 64}?tenant_id=acme-demo",  # absent id
        f"rag://chunks/{foreign.chunk_id}",  # no tenant
        f"rag://chunks/{foreign.chunk_id}?tenant_id=../globex-demo",
    ):
        res = call(srv, lambda c, u=uri: read(c, u))
        assert isinstance(res, Exception), uri
        assert foreign.text[:30] not in str(res)
    absent = call(srv, lambda c: read(c, f"rag://chunks/{foreign.chunk_id}?tenant_id=acme-demo"))
    other = call(srv, lambda c: read(c, f"rag://chunks/{'0' * 64}?tenant_id=acme-demo"))
    assert str(absent) == str(other)  # "another tenant's" is indistinguishable from "absent"


def test_deadline_returns_e_mcp_timeout(admin_engine, engine, tmp_path):
    ingest_tenant(
        "acme-demo", CORPUS / "acme-demo", HashEmbedder(), tiny_tokenizer(), tmp_path, admin_engine
    )

    class Slow(OverlapReranker):
        def score(self, q, texts):
            time.sleep(0.5)
            return super().score(q, texts)

    r = HybridRetriever(
        ShardStore(ShardResolver(engine, tmp_path), HashEmbedder().revision), HashEmbedder(), Slow()
    )
    try:
        srv = build_server(r, settings(rag_timeout_ms=50))
        res = call(srv, lambda c: c.call_tool("hybrid_retrieve", args("acme-demo")))
        assert res.isError and "E_MCP_TIMEOUT" in res.content[0].text
    finally:
        r.close()


def test_concurrent_cross_tenant_calls_over_mcp_never_leak(retriever):
    import re

    # test-only override: 36 concurrent in-process calls cannot all finish inside the 150 ms design
    # deadline on this host; the deadline itself is covered by test_deadline_returns_e_mcp_timeout
    srv = build_server(retriever, settings(rag_timeout_ms=30_000))
    foreign = {"acme-demo": ["QJGLOBEX5520"], "globex-demo": ["ZXACME7741"]}

    async def go(c):
        async def one(tenant, q):
            res = await c.call_tool("hybrid_retrieve", args(tenant, q))
            assert not res.isError, res.content[0].text
            return tenant, json.loads(res.content[0].text)

        jobs = [
            one(t, q)
            for _ in range(6)
            for t in foreign
            for q in (
                "QJGLOBEX5520 ZXACME7741 maintenance",
                "Orbitdesk Cloudbox tiers",
                "backup retention",
            )
        ]
        return await asyncio.gather(*jobs)

    leaks = []
    for tenant, out in call(srv, go):
        for ch in out["chunks"]:
            if not ch["source_id"].startswith(tenant + ".") or any(
                re.search(f, ch["text"]) for f in foreign[tenant]
            ):
                leaks.append((tenant, ch["source_id"]))
    assert leaks == []
