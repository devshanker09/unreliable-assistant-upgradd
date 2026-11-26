"""``VectorIndex`` abstraction and the default HNSW implementation (design.md ADR-011).

HNSW over L2-normalised vectors with the inner-product metric, so the score is cosine similarity.
M = 32 and efConstruction = 200 are the design's starting values; efSearch = 64 (Gate 3).
``IvfPqIndex`` is a stub: selecting it fails loudly rather than silently falling back.
Builds run single-threaded so the same input produces the same index.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

import faiss
import numpy as np

HNSW_M, EF_CONSTRUCTION, EF_SEARCH, TOP_K = 32, 200, 64, 50


class VectorIndex(ABC):
    @abstractmethod
    def build(self, vectors: np.ndarray) -> None: ...
    @abstractmethod
    def add(self, vectors: np.ndarray) -> None: ...
    @abstractmethod
    def search(self, vector: np.ndarray, k: int, ef: int) -> list[tuple[int, float]]: ...
    @abstractmethod
    def save(self, path: Path) -> None: ...
    @abstractmethod
    def load(self, path: Path) -> None: ...
    @property
    @abstractmethod
    def size(self) -> int: ...


def _f32(v: np.ndarray) -> np.ndarray:
    a = np.ascontiguousarray(v, dtype=np.float32)
    return a.reshape(1, -1) if a.ndim == 1 else a


class HnswIndex(VectorIndex):
    def __init__(
        self, dim: int | None = None, m: int = HNSW_M, ef_construction: int = EF_CONSTRUCTION
    ):
        self.dim, self.m, self.ef_construction = dim, m, ef_construction
        self._ix: faiss.IndexHNSWFlat | None = None

    def _new(self, dim: int) -> faiss.IndexHNSWFlat:
        ix = faiss.IndexHNSWFlat(dim, self.m, faiss.METRIC_INNER_PRODUCT)
        ix.hnsw.efConstruction = self.ef_construction
        return ix

    def build(self, vectors: np.ndarray) -> None:
        v = _f32(vectors)
        self.dim = v.shape[1]
        self._ix = self._new(self.dim)
        self._add(v)

    def add(self, vectors: np.ndarray) -> None:
        v = _f32(vectors)
        if self._ix is None:
            self.build(v)
        else:
            self._add(v)

    def _add(self, v: np.ndarray) -> None:
        old = faiss.omp_get_max_threads()
        faiss.omp_set_num_threads(1)  # deterministic build
        try:
            self._ix.add(v)
        finally:
            faiss.omp_set_num_threads(old)

    def search(self, vector: np.ndarray, k: int, ef: int = EF_SEARCH) -> list[tuple[int, float]]:
        if self._ix is None or self._ix.ntotal == 0:
            return []
        self._ix.hnsw.efSearch = max(ef, k)  # HNSW cannot return more than efSearch candidates
        scores, ids = self._ix.search(_f32(vector), min(k, self._ix.ntotal))
        return [(int(i), float(s)) for i, s in zip(ids[0], scores[0], strict=True) if i >= 0]

    def save(self, path: Path) -> None:
        faiss.write_index(self._ix, str(path))

    def load(self, path: Path) -> None:
        ix = faiss.read_index(str(path))
        if not isinstance(ix, faiss.IndexHNSWFlat):
            raise ValueError("unexpected index type")
        self._ix, self.dim = ix, ix.d

    @property
    def size(self) -> int:
        return 0 if self._ix is None else int(self._ix.ntotal)


class IvfPqIndex(VectorIndex):
    """Stub (ADR-011): IVF-PQ needs a per-shard training set; evaluate later."""

    def __init__(self, *_: object, **__: object) -> None:
        raise NotImplementedError("IVF-PQ is not implemented; use VECTOR_INDEX_TYPE=hnsw")

    def build(self, vectors): ...
    def add(self, vectors): ...
    def search(self, vector, k, ef): ...
    def save(self, path): ...
    def load(self, path): ...

    size = 0


def make_index(kind: str) -> VectorIndex:
    if kind == "hnsw":
        return HnswIndex()
    if kind == "ivfpq":
        return IvfPqIndex()
    raise ValueError(f"unknown VECTOR_INDEX_TYPE: {kind!r}")
