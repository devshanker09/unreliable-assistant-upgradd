"""Tab 2: BM25 + RRF lab on the small synthetic corpus (pure functions only).

Dense and cross-encoder columns need the ONNX models and a prebuilt shard index. They are reported
as unavailable unless both are present, and this lab never fabricates a number for them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from retrieval.abstain import THRESHOLD, is_abstain
from retrieval.bm25 import K1, B, Bm25Index
from retrieval.rrf import RRF_K, fuse
from retrieval.text import chunk_hash, lexical_tokens
from workbench.common import CORPUS_DIR, ROOT

DEFAULTS = {"k1": K1, "b": B, "rrf_k": RRF_K, "threshold": THRESHOLD}
UNAVAILABLE = "unavailable"


def load_sections(tenant_id: str, corpus_dir: Path = CORPUS_DIR) -> list[dict[str, str]]:
    """Split the tenant's synthetic docs into sections (a lab simplification: the production
    chunker is a 512-token window and needs the tokenizer). Only this tenant's folder is read."""
    sections: list[dict[str, str]] = []
    for path in sorted((corpus_dir / tenant_id).glob("*.md")):
        blocks: list[tuple[str, list[str]]] = [("(top)", [])]
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                blocks.append((line[3:].strip(), []))
            else:
                blocks[-1][1].append(line)
        for heading, buf in blocks:
            text = "\n".join(buf).strip()
            if text:
                sections.append(
                    {"doc": path.stem, "section": heading, "text": text, "hash": chunk_hash(text)}
                )
    return sections


def dense_stage_status(root: Path = ROOT) -> tuple[bool, str]:
    """(available, reason). Needs both ONNX models and a prebuilt shard index directory."""
    models = [
        root / "models/bge-large-en-v1.5/onnx/model.onnx",
        root / "models/bge-reranker-v2-m3/onnx/model.fp32.onnx",
    ]
    missing = [str(m.relative_to(root)) for m in models if not m.exists()]
    indexes = root / "indexes"
    if not indexes.is_dir() or not any(indexes.iterdir()):
        missing.append("prebuilt index (indexes/)")
    if missing:
        return False, "unavailable: missing " + ", ".join(missing)
    return (
        False,
        "unavailable: models and index exist but live ONNX scoring is not wired into this lab",
    )


def run_lab(
    query: str,
    sections: list[dict[str, str]],
    *,
    k1: float,
    b: float,
    rrf_k: int,
    threshold: float,
    top_n: int = 8,
) -> dict[str, Any]:
    """BM25 (live, with the slider k1/b) then RRF with the slider k. Dense = absent, so RRF has
    one voter; that is stated in ``notes`` rather than hidden."""
    available, reason = dense_stage_status()
    base: dict[str, Any] = {
        "params": {"k1": k1, "b": b, "rrf_k": rrf_k, "threshold": threshold},
        "dense": reason, "cross_encoder": reason, "dense_available": available,
        "rows": [], "abstain": None, "decision_basis": None,
        "notes": ["Dense cosine and cross-encoder: " + UNAVAILABLE + " (see reason)."],
    }  # fmt: skip
    q = lexical_tokens(query)
    if not q or not sections:
        base["abstain"], base["decision_basis"] = True, "no query terms or no documents"
        return base
    index = Bm25Index.build([lexical_tokens(s["text"]) for s in sections], k1=k1, b=b)
    hits = index.search(q)
    fused = fuse([(sections[h.doc]["hash"], h.score) for h in hits], [], k=rrf_k)
    by_hash = {s["hash"]: s for s in sections}
    for rank, f in enumerate(fused[:top_n], 1):
        s = by_hash[f.chunk_hash]
        base["rows"].append(
            {
                "rank": rank, "doc": s["doc"], "section": s["section"],
                "bm25": round(f.bm25_score or 0.0, 4), "bm25_rank": f.bm25_rank,
                "cosine": UNAVAILABLE, "rrf": round(f.rrf, 5), "rrf_norm": round(f.norm, 4),
                "cross_encoder": UNAVAILABLE,
            }
        )  # fmt: skip
    if not fused:
        base["abstain"], base["decision_basis"] = True, "BM25 returned no hits"
    else:
        # PROXY: the min-max RRF score is display-only (A-24), not a cross-encoder probability.
        top = fused[0].norm
        base["abstain"] = is_abstain(top, threshold)
        base["decision_basis"] = (
            f"PROXY (not the cross-encoder): top min-max RRF score {top:.4f} vs threshold "
            f"{threshold:.2f}; rule: abstain when score <= threshold (A-13)"
        )
        base["proxy_score"] = round(top, 4)
    return base


def whatif_abstain(score: float, threshold: float) -> bool:
    """A-13: abstain when score <= threshold (exactly 0.42 abstains)."""
    return is_abstain(score, threshold)
