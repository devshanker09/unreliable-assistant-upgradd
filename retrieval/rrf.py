"""Reciprocal Rank Fusion (design.md §5.1, §5.2).

``RRF(d) = sum over {bm25, dense} of 1 / (60 + rank(d))`` (rank is 1-based), dedup by chunk hash,
pool of 40. Ties: higher dense cosine, then lexicographically lower chunk hash (deterministic).
The min-max normalised score is for display only (A-24).
"""

from __future__ import annotations

from dataclasses import dataclass

RRF_K, POOL = 60, 40


@dataclass(frozen=True)
class Fused:
    chunk_hash: str
    rrf: float
    norm: float
    bm25_score: float | None
    cosine: float | None
    bm25_rank: int | None
    dense_rank: int | None


def fuse(
    bm25: list[tuple[str, float]],
    dense: list[tuple[str, float]],
    k: int = RRF_K,
    pool: int = POOL,
) -> list[Fused]:
    """Inputs are (chunk_hash, raw score) lists, best first. A repeated hash keeps its best rank."""
    info: dict[str, dict] = {}
    for name, hits in (("bm25", bm25), ("dense", dense)):
        for rank, (h, score) in enumerate(hits, 1):
            d = info.setdefault(
                h, {"bm25": None, "dense": None, "rb": None, "rd": None, "rrf": 0.0}
            )
            if d["r" + name[0]] is not None:
                continue  # duplicate within a stage: first (best) occurrence wins
            d["r" + name[0]] = rank
            d[name] = score
            d["rrf"] += 1.0 / (k + rank)
    ordered = sorted(
        info.items(),
        key=lambda kv: (
            -kv[1]["rrf"],
            -(kv[1]["dense"] if kv[1]["dense"] is not None else -2.0),
            kv[0],
        ),
    )[:pool]
    if not ordered:
        return []
    hi, lo = ordered[0][1]["rrf"], ordered[-1][1]["rrf"]
    return [
        Fused(
            h,
            d["rrf"],
            1.0 if hi == lo else (d["rrf"] - lo) / (hi - lo),
            d["bm25"],
            d["dense"],
            d["rb"],
            d["rd"],
        )
        for h, d in ordered
    ]
