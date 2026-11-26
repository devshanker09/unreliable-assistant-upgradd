"""ONNX Runtime bi-encoder and cross-encoder (design.md §5.1, ADR-002, A-40).

CPU execution provider only (this host has no GPU). ``precision`` selects the FP16 or FP32
artifact; FP16 is the design's choice (ADR-002) but ONNX Runtime's CPU kernels may be slower with
it, so both are benchmarked and reported (never assumed). Model files are verified against
``models.lock.json`` before a session is created (fail-closed).
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Protocol

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from retrieval import model_fetch

BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
MAX_LEN = 512
RERANK_BATCH = 32


class Embedder(Protocol):
    name: str
    revision: str
    dim: int

    def embed_passages(self, texts: list[str]) -> np.ndarray: ...
    def embed_query(self, text: str) -> np.ndarray: ...


class Reranker(Protocol):
    name: str
    revision: str

    def score(self, query: str, texts: list[str]) -> list[float]: ...


def _session(path: Path, threads: int | None = None) -> ort.InferenceSession:
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads or os.cpu_count() or 1
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(str(path), so, providers=["CPUExecutionProvider"])


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x)) if x >= 0 else math.exp(x) / (1.0 + math.exp(x))


class OnnxBiEncoder:
    name = "bge-large-en-v1.5"
    dim = 1024

    def __init__(self, models_dir: Path, precision: str = "fp16", verify: bool = True) -> None:
        d = models_dir / self.name
        f = "model.fp16.onnx" if precision == "fp16" else "model.onnx"
        if verify:  # hash only what is loaded
            need = {"tokenizer.json", "config.json", f"onnx/{f}"}
            model_fetch.verify([self.name], models_dir, only=need)
            if precision == "fp16":
                model_fetch.verify_derived(self.name, models_dir, only={f"onnx/{f}"})
        self.revision = model_fetch.revision(self.name)
        self.precision = precision
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(MAX_LEN)
        self.tok.enable_padding()
        self.sess = _session(d / "onnx" / f)
        self.inputs = {i.name for i in self.sess.get_inputs()}

    def _embed(self, texts: list[str]) -> np.ndarray:
        enc = self.tok.encode_batch(texts)
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        feeds = {
            "input_ids": ids,
            "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
        }
        if "token_type_ids" in self.inputs:
            feeds["token_type_ids"] = np.zeros_like(ids)
        hidden = self.sess.run(None, feeds)[0]
        cls = hidden[:, 0, :].astype(np.float32)  # CLS pooling (1_Pooling/config.json)
        return cls / np.maximum(np.linalg.norm(cls, axis=1, keepdims=True), 1e-12)

    def embed_passages(self, texts: list[str], batch: int = 16) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))  # less padding
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for s in range(0, len(order), batch):
            idx = order[s : s + batch]
            out[idx] = self._embed([texts[i] for i in idx])
        return out

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed([BGE_QUERY_PREFIX + text])[0]


class OnnxReranker:
    name = "bge-reranker-v2-m3"

    def __init__(self, models_dir: Path, precision: str = "fp16", verify: bool = True) -> None:
        d = models_dir / self.name
        f = "model.fp16.onnx" if precision == "fp16" else "model.fp32.onnx"
        if verify:  # hash only what is loaded
            model_fetch.verify([self.name], models_dir, only={"tokenizer.json", "config.json"})
            derived = {f"onnx/{f}"} | (
                {"onnx/model.fp32.onnx.data"} if precision == "fp32" else set()
            )
            model_fetch.verify_derived(self.name, models_dir, only=derived)
        self.revision = model_fetch.revision(self.name)
        self.precision = precision
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(MAX_LEN, strategy="only_second")
        self.tok.enable_padding()
        self.sess = _session(d / "onnx" / f)
        self.inputs = {i.name for i in self.sess.get_inputs()}
        self.batches_run = 0  # for tests: the 40-pool must run as 32 + 8

    def score(self, query: str, texts: list[str]) -> list[float]:
        scores: list[float] = []
        for s in range(0, len(texts), RERANK_BATCH):
            part = texts[s : s + RERANK_BATCH]
            enc = self.tok.encode_batch([(query, t) for t in part])
            feeds = {
                "input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
            }
            logits = self.sess.run(None, {k: v for k, v in feeds.items() if k in self.inputs})[0]
            scores += [_sigmoid(float(x)) for x in np.asarray(logits, dtype=np.float32).reshape(-1)]
            self.batches_run += 1
        return scores
