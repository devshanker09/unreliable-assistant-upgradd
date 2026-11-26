"""Tab 4: tenant subgraph (DOT), note viewer, token-savings measure. One tenant at a time."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from vault.graph import MAX_DEPTH, TenantGraph, build_tenant_graph
from workbench.common import VAULT_DIR

SAVINGS_LABEL = (
    "measured on the synthetic vault of the active tenant (token estimate = word and punctuation "
    "pieces, not a model tokenizer); not the Blueprint's 320/1400 claim"
)


def load_graph(tenant_id: str, vault_dir: Path = VAULT_DIR) -> TenantGraph | None:
    """Only knowledge_vault/<tenant>/ is read. Missing vault -> None (shown as 'not available')."""
    if not (vault_dir / tenant_id).is_dir():
        return None
    return build_tenant_graph(vault_dir, tenant_id)


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def subgraph_dot(graph: TenantGraph, anchor: str, depth: int) -> tuple[str, dict[str, Any]]:
    """DOT text for the anchor's subgraph (depth clamped to <= 2). Contains only this graph's
    notes, because the graph was built from one tenant's directory."""
    sub = graph.subgraph(anchor, min(depth, MAX_DEPTH))
    start = graph.resolve(anchor)
    lines = ["graph G {", "  rankdir=LR;", "  node [shape=box, style=rounded, fontsize=10];"]
    for n in sub.nodes:
        extra = ', style="rounded,filled", fillcolor="#cfe8ff"' if n == start else ""
        lines.append(f"  {_q(n)} [label={_q(graph.notes[n].title)}{extra}];")
    lines += [f"  {_q(a)} -- {_q(b)};" for a, b in sub.edges]
    lines.append("}")
    return "\n".join(lines), {"nodes": sub.nodes, "edges": len(sub.edges),
                              "token_estimate": sub.token_estimate}  # fmt: skip


def token_savings(graph: TenantGraph, anchor: str, depth: int) -> dict[str, Any]:
    _, info = subgraph_dot(graph, anchor, depth)
    raw = graph.raw_tokens()
    sub = info["token_estimate"]
    return {
        "subgraph_tokens": sub, "all_notes_tokens": raw,
        "saved_pct": round(100 * (1 - sub / raw), 1) if raw else None,
        "label": SAVINGS_LABEL,
    }  # fmt: skip


def note_text(graph: TenantGraph, note_id: str) -> str | None:
    n = graph.notes.get(note_id)  # only this tenant's notes are addressable
    return f"# {n.title}\n\n{n.body}" if n else None
