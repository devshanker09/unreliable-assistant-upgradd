"""Stage 1: BM25Okapi over an inverted index (design.md §5.1).

k1 = 1.25, b = 0.75, top_k = 50. The scoring formula and the negative-idf floor are those of
``rank_bm25.BM25Okapi`` (epsilon = 0.25), which the tests use as an oracle. Unlike rank-bm25, only
documents that contain a query term are touched (inverted index). The index is persisted as JSON
(never pickle) so loading it cannot execute code.
"""

from __future__ import annotations

import heapq
import math
from collections import Counter, defaultdict
from dataclasses import dataclass

K1, B, EPSILON, TOP_K = 1.25, 0.75, 0.25, 50


@dataclass(frozen=True)
class Bm25Hit:
    doc: int
    score: float  # raw BM25 score, preserved (Gate 3)


class Bm25Index:
    def __init__(
        self,
        doc_len: list[int],
        postings: dict[str, list[tuple[int, int]]],
        k1: float = K1,
        b: float = B,
    ) -> None:
        self.k1, self.b = k1, b
        self.doc_len = doc_len
        self.postings = postings
        n = len(doc_len)
        self.avgdl = (sum(doc_len) / n) if n else 0.0
        idf = {t: math.log(n - len(p) + 0.5) - math.log(len(p) + 0.5) for t, p in postings.items()}
        avg_idf = (sum(idf.values()) / len(idf)) if idf else 0.0
        floor = EPSILON * avg_idf
        self.idf = {t: (v if v >= 0 else floor) for t, v in idf.items()}

    @classmethod
    def build(cls, tokenized: list[list[str]], k1: float = K1, b: float = B) -> Bm25Index:
        post: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for i, toks in enumerate(tokenized):
            for term, tf in Counter(toks).items():
                post[term].append((i, tf))
        return cls([len(t) for t in tokenized], dict(post), k1, b)

    def search(self, query_tokens: list[str], top_k: int = TOP_K) -> list[Bm25Hit]:
        scores: dict[int, float] = defaultdict(float)
        for term in query_tokens:  # repeated query terms count repeatedly, as in rank-bm25
            idf = self.idf.get(term)
            if idf is None:
                continue
            for doc, tf in self.postings[term]:
                denom = tf + self.k1 * (1 - self.b + self.b * self.doc_len[doc] / self.avgdl)
                scores[doc] += idf * tf * (self.k1 + 1) / denom
        best = heapq.nsmallest(top_k, scores.items(), key=lambda kv: (-kv[1], kv[0]))
        return [Bm25Hit(d, s) for d, s in best if s > 0]

    def to_json(self) -> dict:
        return {
            "k1": self.k1,
            "b": self.b,
            "doc_len": self.doc_len,
            "postings": {t: [list(x) for x in p] for t, p in sorted(self.postings.items())},
        }

    @classmethod
    def from_json(cls, d: dict) -> Bm25Index:
        return cls(
            [int(x) for x in d["doc_len"]],
            {t: [(int(a), int(c)) for a, c in p] for t, p in d["postings"].items()},
            float(d["k1"]),
            float(d["b"]),
        )
