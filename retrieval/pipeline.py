"""Three-stage hybrid retrieval pipeline (design.md §5.1 to §5.6).

BM25 and dense run in parallel on a bounded pool (``rag_pool = 64``); RRF fuses to a pool of 40;
the cross-encoder scores the pool in micro-batches of 32 (so 32 + 8); chunks must score strictly
above 0.42 to be returned (at most ``top_k <= 4``). If none do, ``abstain`` is true and no chunk
text is returned. Everything runs inside ONE tenant's shard: no other tenant's candidates exist
at any stage. Logging carries ids and counts only, never chunk text.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from contracts.tools import Chunk
from retrieval.abstain import THRESHOLD, Abstention, abstention_from, is_abstain
from retrieval.bm25 import TOP_K as BM25_TOP_K
from retrieval.index import EF_SEARCH
from retrieval.index import TOP_K as DENSE_TOP_K
from retrieval.rrf import fuse
from retrieval.shards import Shard, ShardStore
from retrieval.text import lexical_tokens

log = logging.getLogger("retrieval.pipeline")
RERANK_K = 4


@dataclass
class RetrieveResult:
    chunks: list[Chunk]
    top_score: float
    abstain: bool
    stage_ms: dict[str, float]
    abstention: Abstention | None = None
    debug: dict = field(default_factory=dict)  # per-stage detail for the lab tool only


class HybridRetriever:
    def __init__(
        self,
        store: ShardStore,
        embedder,
        reranker,
        pool_size: int = 64,
        threshold: float = THRESHOLD,
        ef_search: int = EF_SEARCH,
    ) -> None:
        self.store, self.embedder, self.reranker = store, embedder, reranker
        self.threshold, self.ef = threshold, ef_search
        self.pool = ThreadPoolExecutor(max_workers=pool_size, thread_name_prefix="rag")

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    # -- stages -------------------------------------------------------------------------------
    def _bm25(self, shard: Shard, query: str) -> tuple[list[tuple[str, float]], float]:
        t = time.perf_counter()
        hits = shard.bm25.search(lexical_tokens(query), BM25_TOP_K)
        out = [(shard.chunks[h.doc].chunk_id, h.score) for h in hits]
        return out, (time.perf_counter() - t) * 1000

    def _dense(self, shard: Shard, query: str) -> tuple[list[tuple[str, float]], float]:
        t = time.perf_counter()
        qv = self.embedder.embed_query(query)
        hits = shard.index.search(qv, DENSE_TOP_K, self.ef)
        out = [(shard.chunks[i].chunk_id, s) for i, s in hits]
        return out, (time.perf_counter() - t) * 1000

    # -- public -------------------------------------------------------------------------------
    def retrieve(
        self, tenant_id: str, query: str, top_k: int = RERANK_K, debug: bool = False
    ) -> RetrieveResult:
        top_k = max(1, min(top_k, RERANK_K))
        shard = self.store.get(tenant_id)  # registry check + integrity verified here

        fb = self.pool.submit(self._bm25, shard, query)
        fd = self.pool.submit(self._dense, shard, query)
        bm25, t_bm25 = fb.result()
        dense, t_dense = fd.result()

        t = time.perf_counter()
        fused = fuse(bm25, dense)
        t_rrf = (time.perf_counter() - t) * 1000

        t = time.perf_counter()
        texts = [shard.chunks[shard.by_id[f.chunk_hash]].text for f in fused]
        scores = self.reranker.score(query, texts) if fused else []
        t_rerank = (time.perf_counter() - t) * 1000
        ready = time.perf_counter()  # "top score available" (A-26)

        ranked = sorted(
            zip(fused, scores, strict=True), key=lambda p: -p[1]
        )  # stable: RRF order breaks ties
        top_score = float(ranked[0][1]) if ranked else 0.0
        abstain = is_abstain(top_score, self.threshold)
        chunks: list[Chunk] = []
        if not abstain:
            for f, s in ranked:
                if s > self.threshold and len(chunks) < top_k:
                    rec = shard.chunks[shard.by_id[f.chunk_hash]]
                    chunks.append(
                        Chunk(
                            chunk_id=rec.chunk_id,
                            text=rec.text,
                            source_id=rec.doc_id,
                            bm25_score=f.bm25_score,
                            cosine=f.cosine,
                            rrf_score=float(f.rrf),
                            rerank_score=float(s),
                        )
                    )
        stage = {"bm25": t_bm25, "dense": t_dense, "rrf": t_rrf, "rerank": t_rerank}
        result = RetrieveResult(
            chunks,
            min(max(top_score, 0.0), 1.0),
            abstain,
            stage,
            abstention_from(ready) if abstain else None,
        )
        if debug:
            result.debug = {
                "bm25": [(h, s) for h, s in bm25],
                "dense": [(h, s) for h, s in dense],
                "fused": [(f.chunk_hash, f.rrf, f.norm) for f in fused],
                "rerank": [(f.chunk_hash, float(s)) for f, s in ranked],
            }
        log.info(
            "retrieve",
            extra={
                "tenant_id": tenant_id,
                "doc_ids": ",".join(c.source_id for c in chunks),
                "n_candidates": len(fused),
                "abstain": abstain,
            },
        )
        return result
