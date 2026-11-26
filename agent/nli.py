"""Local NLI cross-encoder (design.md §7.1, A-42): ONNX, no network at runtime.

Model: ``cross-encoder/nli-MiniLM2-L6-H768`` (Apache-2.0) at a pinned revision; file digests are in
``nli.lock.json`` and verified at load (fail-closed). This model is NOT part of the hybrid-rag
signed manifest or ``models.lock.json`` (kept separate so those signed artifacts do not change).
Its choice has not been benchmarked against alternatives (A-43 open).

Label order comes from the model's ``config.json`` and is checked at load.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

ROOT = Path(__file__).resolve().parents[1]
NAME = "nli-minilm2-l6-h768"
REPO = "cross-encoder/nli-MiniLM2-L6-H768"
REVISION = "b95119ce93d3e065de6214e38cd4a97b0f2f2c6d"
LOCK_PATH = ROOT / "nli.lock.json"
FILES = [
    "onnx/model.onnx", "tokenizer.json", "tokenizer_config.json", "config.json",
    "special_tokens_map.json", "vocab.json", "merges.txt",
]  # fmt: skip
MAX_LEN = 512


@dataclass(frozen=True)
class NliProbs:
    entailment: float
    neutral: float
    contradiction: float


class NliScorer(Protocol):
    model_id: str  # revision + digest, recorded in the audit event

    def score(self, pairs: list[tuple[str, str]]) -> list[NliProbs]:
        """``(premise, hypothesis)`` pairs -> probabilities."""
        ...


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch_and_lock(models_dir: Path) -> None:
    from huggingface_hub import snapshot_download

    dest = models_dir / NAME
    snapshot_download(repo_id=REPO, revision=REVISION, allow_patterns=FILES, local_dir=dest)
    files = {f: _sha(dest / f) for f in FILES}
    LOCK_PATH.write_text(
        json.dumps({"repo": REPO, "revision": REVISION, "files": files}, indent=2, sort_keys=True)
        + "\n"
    )


def verify(models_dir: Path, lock_path: Path = LOCK_PATH) -> str:
    """Raise RuntimeError if any locked file is missing or changed. Returns the model id string."""
    lock = json.loads(lock_path.read_text())
    for rel, digest in lock["files"].items():
        p = models_dir / NAME / rel
        if not p.is_file() or _sha(p) != digest:
            raise RuntimeError(f"nli model failed integrity check: {rel}")
    return f"{lock['revision'][:12]}:{lock['files']['onnx/model.onnx'][:12]}"


class OnnxNli:
    def __init__(self, models_dir: Path, lock_path: Path = LOCK_PATH) -> None:
        self.model_id = verify(models_dir, lock_path)
        d = models_dir / NAME
        labels = json.loads((d / "config.json").read_text())["id2label"]
        order = [labels[str(i)].lower() for i in range(3)]
        if sorted(order) != ["contradiction", "entailment", "neutral"]:
            raise RuntimeError("unexpected NLI label set")
        self._idx = {name: order.index(name) for name in order}
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(MAX_LEN, strategy="only_first")  # keep the hypothesis whole
        self.tok.enable_padding()
        so = ort.SessionOptions()
        so.log_severity_level = 3
        self.sess = ort.InferenceSession(
            str(d / "onnx" / "model.onnx"), so, providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self.sess.get_inputs()}

    def score(self, pairs: list[tuple[str, str]]) -> list[NliProbs]:
        if not pairs:
            return []
        enc = self.tok.encode_batch(pairs)
        feeds = {
            "input_ids": np.array([e.ids for e in enc], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
            "token_type_ids": np.array([e.type_ids for e in enc], dtype=np.int64),
        }
        logits = self.sess.run(None, {k: v for k, v in feeds.items() if k in self._inputs})[0]
        z = np.asarray(logits, dtype=np.float64)
        p = np.exp(z - z.max(axis=1, keepdims=True))
        p /= p.sum(axis=1, keepdims=True)
        return [
            NliProbs(
                entailment=float(r[self._idx["entailment"]]),
                neutral=float(r[self._idx["neutral"]]),
                contradiction=float(r[self._idx["contradiction"]]),
            )
            for r in p
        ]
