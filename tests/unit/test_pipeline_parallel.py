"""R9 (design §5.3, NFR-07): BM25 and dense run in parallel on a bounded pool. No database needed."""

from __future__ import annotations

import threading
import time

from retrieval.pipeline import HybridRetriever
from tests.fakes import FixedReranker, HashEmbedder


class StubStore:
    def get(self, tenant_id):  # the patched stages ignore the shard
        return object()


def make(pool_size=64):
    r = HybridRetriever(StubStore(), HashEmbedder(), FixedReranker([]), pool_size=pool_size)
    return r


def test_bm25_and_dense_overlap_in_time():
    r = make()
    seen = {}

    def stage(name):
        def run(shard, query):
            seen[name] = (time.perf_counter(), threading.get_ident())
            time.sleep(0.2)
            seen[name] += (time.perf_counter(),)
            return [], 200.0

        return run

    r._bm25, r._dense = stage("bm25"), stage("dense")
    t = time.perf_counter()
    r.retrieve("t", "q")
    wall = time.perf_counter() - t
    r.close()
    assert wall < 0.35  # two 200 ms stages finished in about one stage's time, not two
    assert seen["bm25"][1] != seen["dense"][1]  # on different worker threads
    assert (
        seen["bm25"][0] < seen["dense"][2] and seen["dense"][0] < seen["bm25"][2]
    )  # intervals overlap


def test_pool_is_bounded_by_the_configured_size():
    r = make(pool_size=3)
    assert r.pool._max_workers == 3
    assert make().pool._max_workers == 64  # rag_pool = 64 (NFR-07)
    r.close()
