"""Extractive observation compressor (design.md §9: strips boilerplate keys, <= 180 tokens).

Keeps, per chunk, the sentences that best overlap the query, prefixed with the citation id
(``source_id``) so the answer can still cite. Scores, hashes and stage timings are dropped. The
budget is measured with the same piece counter as the vault (an estimate, not a model tokenizer),
and the output is hard-truncated to the budget, so the cap always holds by that counter.
"""

from __future__ import annotations

import re
from typing import Any

from retrieval.text import STOPWORDS
from vault.graph import estimate_tokens

MAX_TOKENS = 180
_SENT = re.compile(r"(?<=[.!?])\s+|\n+")
_WORD = re.compile(r"[a-z0-9]+")
BOILERPLATE_KEYS = frozenset(
    {"chunk_id", "bm25_score", "cosine", "rrf_score", "rerank_score", "stage_ms", "top_score"}
)


def _terms(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in STOPWORDS}


def _truncate(text: str, budget: int) -> str:
    out: list[str] = []
    used = 0
    for word in text.split():
        cost = estimate_tokens(word)
        if used + cost > budget:
            break
        out.append(word)
        used += cost
    return " ".join(out)


def compress_chunks(chunks: list[dict[str, Any]], query: str, max_tokens: int = MAX_TOKENS) -> str:
    q = _terms(query)
    per_chunk = max(1, max_tokens // max(1, len(chunks)))
    parts: list[str] = []
    for c in chunks:
        sentences = [s.strip() for s in _SENT.split(str(c.get("text", ""))) if s.strip()]
        ranked = sorted(
            range(len(sentences)),
            key=lambda i: (-len(q & _terms(sentences[i])), i),  # most overlap, then original order
        )
        chosen: list[int] = []
        used = 0
        label = f"[{c.get('source_id', '?')}] "
        budget = per_chunk - estimate_tokens(label)
        for i in ranked:
            cost = estimate_tokens(sentences[i])
            if used + cost <= budget:
                chosen.append(i)
                used += cost
        text = " ".join(sentences[i] for i in sorted(chosen)) or _truncate(
            sentences[0] if sentences else "", max(budget, 0)
        )
        parts.append(label + text)
    return _truncate(" ".join(parts), max_tokens)


def compress_observation(tool_name: str, output: dict[str, Any], query: str) -> str:
    """One observation string, <= ``MAX_TOKENS`` by the module's counter."""
    if "chunks" in output:
        body = compress_chunks(output["chunks"], query)
        return body if body else "No relevant documentation found."
    if "nodes" in output:  # graphify subgraph
        return _truncate(
            "Related notes: " + ", ".join(output["nodes"]) + ". Links: "
            + ", ".join(f"{a}-{b}" for a, b in output.get("edges", [])),
            MAX_TOKENS,
        )  # fmt: skip
    kept = {k: v for k, v in output.items() if k not in BOILERPLATE_KEYS}
    return _truncate(f"{tool_name}: {kept}", MAX_TOKENS)
