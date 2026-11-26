"""Deterministic stand-ins for the ONNX models so pipeline tests need no model files."""

from __future__ import annotations

import hashlib
import math
import re

import numpy as np

from retrieval.text import lexical_tokens

DIM = 256


class HashEmbedder:
    name, revision, dim = "hash-embedder", "test-rev-1", DIM

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(DIM, dtype=np.float32)
        for tok in lexical_tokens(text):
            h = int.from_bytes(hashlib.sha256(tok.encode()).digest()[:4], "big")
            v[h % DIM] += 1.0
        n = np.linalg.norm(v)
        return v / n if n else v

    def embed_passages(self, texts):
        return np.stack([self._vec(t) for t in texts]) if texts else np.zeros((0, DIM), np.float32)

    def embed_query(self, text):
        return self._vec(text)


class OverlapReranker:
    """Sigmoid of weighted token overlap: high for relevant passages, low for unrelated ones."""

    name, revision = "overlap-reranker", "test-rev-1"

    def __init__(self) -> None:
        self.batches: list[int] = []

    def score(self, query, texts):
        q = set(lexical_tokens(query))
        out = []
        for i in range(0, len(texts), 32):
            part = texts[i : i + 32]
            self.batches.append(len(part))
            for t in part:
                overlap = len(q & set(lexical_tokens(t)))
                out.append(1 / (1 + math.exp(-(2.5 * overlap - 2.0))) if q else 0.0)
        return out


class FixedReranker:
    """Returns preset scores in order (for boundary tests)."""

    name, revision = "fixed", "test-rev-1"

    def __init__(self, scores):
        self.scores = list(scores)

    def score(self, query, texts):
        return (self.scores + [0.0] * len(texts))[: len(texts)]


def tiny_tokenizer():
    from tokenizers import Tokenizer, models, pre_tokenizers

    tok = Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    return tok


CANARY = re.compile(r"(ZXACME7741|QJGLOBEX5520|VKINITECH9083)")
