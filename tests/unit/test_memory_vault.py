"""M6: vault notes and graph, graphify server, goal anchor, compressor, window (design §9, §19)."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from mcp_servers.graphify_server import VaultStore, build_server
from memory.compressor import MAX_TOKENS, compress_observation
from memory.goal_anchor import POLICY_CONSTRAINTS, GoalAnchorBlock, normalize_entities
from memory.window import InMemoryWindow, RedisWindow, Turn
from vault.graph import TenantGraph, build_tenant_graph, estimate_tokens
from vault.notes import NoteError, parse_note

VAULT = Path(__file__).resolve().parents[2] / "knowledge_vault"
NOTE = "---\nid: t.a\ndomain: d\nrisk_tier: low\nversion: '1'\n---\nBody [[t.b]] and [[Missing]]\n"


# ------------------------------------------------------------------------------ notes / graph
def test_note_requires_frontmatter_fields():
    assert parse_note(NOTE).links == ("t.b", "Missing")
    for bad in ("no front matter", "---\nid: x\n---\nbody", "---\n- list\n---\nbody"):
        with pytest.raises(NoteError):
            parse_note(bad)
    with pytest.raises(NoteError, match="bad_id"):
        parse_note("---\nid: ../../etc\ndomain: d\nrisk_tier: l\nversion: 1\n---\nx")


def _g() -> TenantGraph:
    def n(i, links):
        body = " ".join(f"[[{x}]]" for x in links)
        return parse_note(f"---\nid: {i}\ndomain: d\nrisk_tier: l\nversion: 1\n---\nText {body}")

    # chain a - b - c - d - e
    return TenantGraph(
        [n("a", ["b"]), n("b", ["c"]), n("c", ["d", "ghost"]), n("d", ["e"]), n("e", [])]
    )


def test_subgraph_depth_is_bounded_and_dangling_links_dropped():
    g = _g()
    assert g.subgraph("a", 0).nodes == ["a"]
    assert g.subgraph("a", 1).nodes == ["a", "b"]
    assert g.subgraph("a", 2).nodes == ["a", "b", "c"]
    assert g.subgraph("c", 2).nodes == ["c", "b", "d", "a", "e"]
    assert g.subgraph("a", 9).nodes == g.subgraph("a", 2).nodes  # capped at depth 2
    assert all("ghost" not in e for e in g.subgraph("c", 2).edges)
    assert g.subgraph("unknown").nodes == []


def test_real_vault_graphs_never_cross_tenants():
    graphs = {t.name: build_tenant_graph(VAULT, t.name) for t in VAULT.iterdir() if t.is_dir()}
    assert len(graphs) >= 3
    for tenant, g in graphs.items():
        assert all(i.startswith(tenant + ".") for i in g.notes)
        for node in g.subgraph(next(iter(g.notes)), 2).nodes:
            assert node.startswith(tenant + ".")
    other = next(t for t in graphs if t != "acme-demo")
    assert graphs["acme-demo"].subgraph(next(iter(graphs[other].notes))).nodes == []
    canaries = {"acme-demo": "ZXACME7741", "globex-demo": "QJGLOBEX5520"}
    text = " ".join(n.body for n in graphs["globex-demo"].notes.values())
    assert canaries["acme-demo"] not in text


def test_subgraph_is_smaller_than_injecting_everything():
    g = build_tenant_graph(VAULT, "acme-demo")
    sub = g.subgraph("acme-demo.provisioning.steps", 2)
    assert 0 < sub.token_estimate < g.raw_tokens()  # measured here, no 320/1400 claim


# ------------------------------------------------------------------------------ graphify server
async def test_graphify_server_scopes_to_tenant_and_validates():
    mcp = build_server(VaultStore(VAULT))
    out = await mcp.call_tool(
        "graphify_subgraph", {"anchor": "acme-demo.provisioning.steps", "tenant_id": "acme-demo"}
    )
    payload = json.loads(out[0][0].text) if isinstance(out, tuple) else json.loads(out[0].text)
    assert payload["nodes"][0] == "acme-demo.provisioning.steps"
    assert all(n.startswith("acme-demo.") for n in payload["nodes"])
    for args in (
        {"anchor": "x", "tenant_id": "../etc"},
        {"anchor": "x", "tenant_id": "nobody"},
        {"anchor": "x", "tenant_id": "acme-demo", "depth": 3},
    ):
        with pytest.raises(ToolError):
            await mcp.call_tool("graphify_subgraph", args)


async def test_graphify_resource_requires_tenant_and_hides_other_tenants():
    mcp = build_server(VaultStore(VAULT))
    own = await mcp.read_resource("vault://notes/acme-demo.provisioning.steps?tenant_id=acme-demo")
    assert "Create the tenant record" in own[0].content
    for uri in (
        "vault://notes/acme-demo.provisioning.steps",
        "vault://notes/acme-demo.provisioning.steps?tenant_id=globex-demo",
    ):
        with pytest.raises(Exception, match="E_RBAC|not_found"):
            await mcp.read_resource(uri)


# ---------------------------------------------------------------------------------- goal anchor
def test_goal_anchor_is_immutable_and_normalises_entities():
    a = GoalAnchorBlock.create("tenant_a", "Check SKU99 and lot 44, also sku-7")
    assert a.entity_ids == ("SKU-099", "SKU-007", "LOT-00044")
    assert normalize_entities("nothing here") == ()
    with pytest.raises(AttributeError):
        a.intent = "something else"  # type: ignore[misc]
    text = a.render()
    assert text.startswith("GOAL (tenant tenant_a)") and all(c in text for c in POLICY_CONSTRAINTS)


# ------------------------------------------------------------------------------------ compressor
CHUNKS = {
    "chunks": [
        {
            "chunk_id": "a" * 64, "source_id": "doc-1", "bm25_score": 3.1, "cosine": 0.8,
            "rrf_score": 0.03, "rerank_score": 0.9,
            "text": "Intro filler sentence. " * 30 + "Provisioning has five steps: create, assign, invite, enable, run.",
        },
        {"chunk_id": "b" * 64, "source_id": "doc-2", "rerank_score": 0.7, "text": "Word " * 400},
    ],
    "top_score": 0.9, "abstain": False, "stage_ms": {"bm25": 1.0},
}  # fmt: skip


def test_compressed_observation_respects_cap_and_keeps_relevant_sentence_and_citation():
    out = compress_observation("hybrid_retrieve", CHUNKS, "how many provisioning steps")
    assert estimate_tokens(out) <= MAX_TOKENS
    assert "five steps" in out and "[doc-1]" in out and "[doc-2]" in out
    for noise in ("bm25", "rrf_score", "stage_ms", "a" * 64):
        assert noise not in out


def test_compressor_handles_empty_and_other_outputs():
    assert compress_observation("hybrid_retrieve", {"chunks": []}, "q")
    g = compress_observation("graphify_subgraph", {"nodes": ["x", "y"], "edges": [["x", "y"]]}, "q")
    assert "x" in g and estimate_tokens(g) <= MAX_TOKENS
    big = compress_observation("t", {"blob": "w " * 2000, "stage_ms": 1}, "q")
    assert estimate_tokens(big) <= MAX_TOKENS and "stage_ms" not in big


# --------------------------------------------------------------------------------------- window
def test_window_keeps_last_three_turns_per_tenant_session():
    w, s = InMemoryWindow(), uuid4()
    for i in range(5):
        w.append("tenant_a", s, Turn(f"a{i}", f"o{i}"))
    assert [t.action for t in w.turns("tenant_a", s)] == ["a2", "a3", "a4"]
    assert w.turns("tenant_b", s) == []  # same session id, other tenant


class FakeRedis:
    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.ttl: dict[str, int] = {}

    def pipeline(self):
        outer, ops = self, []

        class P:
            def rpush(self, k, v):
                ops.append(lambda: outer.lists.setdefault(k, []).append(v))

            def ltrim(self, k, a, b):
                ops.append(lambda: outer.lists.__setitem__(k, outer.lists[k][a:]))

            def expire(self, k, t):
                ops.append(lambda: outer.ttl.__setitem__(k, t))

            def execute(self):
                [o() for o in ops]  # noqa: E704

        return P()

    def lrange(self, k, a, b):
        return self.lists.get(k, [])


def test_redis_window_is_tenant_keyed_and_bounded():
    r, s = FakeRedis(), uuid4()
    w = RedisWindow(r)  # type: ignore[arg-type]
    for i in range(4):
        w.append("tenant_a", s, Turn(f"a{i}", "o"))
    assert [t.action for t in w.turns("tenant_a", s)] == ["a1", "a2", "a3"]
    assert w.turns("tenant_b", s) == [] and all(k.startswith("t:tenant_a:") for k in r.lists)
    assert r.ttl and all(v == 900 for v in r.ttl.values())
