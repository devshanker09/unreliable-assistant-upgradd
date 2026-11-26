"""Structural graph over a tenant's notes and bounded subgraph extraction (Gate 17, design §19).

Native implementation. The external ``graphify`` CLI named in the Blueprint was not used or
verified (design A-31); this module produces the same artifact shape (``graph.json``: nodes and
edges) and the same query (anchor + depth <= 2). Wikilinks are treated as undirected for traversal.
Token counts are an estimate (word and punctuation pieces), not a model tokenizer.
"""

from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path

from contracts.tools import GraphifyOut
from vault.notes import Note, load_notes

MAX_DEPTH = 2
_PIECE = re.compile(r"\w+|[^\w\s]")


def estimate_tokens(text: str) -> int:
    return len(_PIECE.findall(text))


class TenantGraph:
    def __init__(self, notes: list[Note]) -> None:
        self.notes = {n.id: n for n in notes}
        self._alias = {n.title.casefold(): n.id for n in notes}
        adj: dict[str, set[str]] = {n.id: set() for n in notes}
        for n in notes:
            for link in n.links:
                target = self.resolve(link)
                if target and target != n.id:  # dangling links are dropped, not invented
                    adj[n.id].add(target)
                    adj[target].add(n.id)
        self.adj = adj

    def resolve(self, anchor: str) -> str | None:
        if anchor in self.notes:
            return anchor
        return self._alias.get(anchor.strip().casefold())

    def subgraph(self, anchor: str, depth: int = MAX_DEPTH) -> GraphifyOut:
        depth = max(0, min(depth, MAX_DEPTH))
        start = self.resolve(anchor)
        if start is None:
            return GraphifyOut(nodes=[], edges=[], token_estimate=0)
        seen = {start: 0}
        queue = deque([start])
        while queue:
            cur = queue.popleft()
            if seen[cur] == depth:
                continue
            for nxt in sorted(self.adj[cur]):
                if nxt not in seen:
                    seen[nxt] = seen[cur] + 1
                    queue.append(nxt)
        nodes = sorted(seen, key=lambda n: (seen[n], n))
        keep = set(nodes)
        edges = sorted({tuple(sorted((a, b))) for a in keep for b in self.adj[a] if b in keep})
        text = " ".join(self.notes[n].title + ". " + self.notes[n].body for n in nodes)
        return GraphifyOut(
            nodes=nodes, edges=[(a, b) for a, b in edges], token_estimate=estimate_tokens(text)
        )

    def to_json(self) -> dict:
        edges = sorted({tuple(sorted((a, b))) for a, bs in self.adj.items() for b in bs})
        return {
            "nodes": [
                {"id": n.id, "title": n.title, "domain": n.domain, "risk_tier": n.risk_tier}
                for n in self.notes.values()
            ],
            "edges": [list(e) for e in edges],
        }

    def raw_tokens(self) -> int:
        """Tokens of every note: the 'inject everything' baseline for the savings figure."""
        return estimate_tokens(" ".join(n.title + ". " + n.body for n in self.notes.values()))


def build_tenant_graph(vault_root: Path, tenant_id: str) -> TenantGraph:
    return TenantGraph(load_notes(vault_root / tenant_id))


def write_graph_json(vault_root: Path, tenant_id: str) -> Path:
    graph = build_tenant_graph(vault_root, tenant_id)
    out = vault_root / tenant_id / "graph.json"
    out.write_text(json.dumps(graph.to_json(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out
