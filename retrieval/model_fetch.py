"""Pinned model acquisition (design.md NFR-12, ADR-002, A-40).

Only ``safetensors`` / ``onnx`` weights and tokenizer/config files are downloaded, at an exact
commit revision. Pickle-based weights (``pytorch_model.bin``) are never fetched and
``trust_remote_code`` is never used. Every downloaded file's SHA-256 is recorded in
``models.lock.json`` (tracked) and verified again at load time.

CLI:  python -m retrieval.model_fetch fetch | verify
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODELS_DIR = ROOT / "models"
LOCK_PATH = ROOT / "models.lock.json"

# name -> (repo, pinned commit, allowed file patterns)
MODELS: dict[str, tuple[str, str, list[str]]] = {
    "bge-large-en-v1.5": (
        "BAAI/bge-large-en-v1.5",
        "d4aa6901d3a41ba39fb536a557fa166f842b0e09",  # MIT
        [
            "onnx/model.onnx",
            "tokenizer.json",
            "tokenizer_config.json",
            "special_tokens_map.json",
            "vocab.txt",
            "config.json",
            "1_Pooling/config.json",
            "modules.json",
            "sentence_bert_config.json",
        ],
    ),
    "bge-reranker-v2-m3": (
        "BAAI/bge-reranker-v2-m3",
        "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e",  # Apache-2.0
        [
            "model.safetensors",
            "config.json",
            "tokenizer.json",
            "tokenizer_config.json",
            "special_tokens_map.json",
            "sentencepiece.bpe.model",
        ],
    ),
}
FORBIDDEN_SUFFIXES = (".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt", ".h5", ".msgpack")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch() -> None:
    from huggingface_hub import snapshot_download

    lock: dict = {}
    for name, (repo, rev, patterns) in MODELS.items():
        if any(p.endswith(FORBIDDEN_SUFFIXES) for p in patterns):
            raise RuntimeError("pickle-based weights are not allowed")
        dest = MODELS_DIR / name
        snapshot_download(repo_id=repo, revision=rev, allow_patterns=patterns, local_dir=dest)
        files = {
            str(p.relative_to(dest)): sha256_file(p)
            for p in sorted(dest.rglob("*"))
            if p.is_file() and ".cache" not in p.parts
        }
        bad = [f for f in files if f.endswith(FORBIDDEN_SUFFIXES)]
        if bad:
            raise RuntimeError(f"forbidden weight format downloaded: {bad}")
        lock[name] = {"repo": repo, "revision": rev, "files": files}
    LOCK_PATH.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")


def verify(
    names: list[str] | None = None,
    root: Path = MODELS_DIR,
    lock_path: Path = LOCK_PATH,
    only: set[str] | None = None,
) -> None:
    """Raise if a locked file is missing or its digest differs (fail-closed).

    ``only`` restricts the check to those relative paths (startup hashes just what it loads).
    """
    lock = json.loads(lock_path.read_text())
    for name in names or list(lock):
        entry = lock.get(name)
        if entry is None:
            raise RuntimeError(f"model {name!r} not in models.lock.json")
        for rel, digest in entry["files"].items():
            if only is not None and rel not in only:
                continue
            p = root / name / rel
            if not p.is_file() or sha256_file(p) != digest:
                raise RuntimeError(f"model file failed integrity check: {name}/{rel}")


def revision(name: str, lock_path: Path = LOCK_PATH) -> str:
    return json.loads(lock_path.read_text())[name]["revision"]


def record_derived(name: str, files: list[Path], tool: str, lock_path: Path = LOCK_PATH) -> None:
    """Record digests of locally derived artifacts (FP16 / exported ONNX) next to the source."""
    lock = json.loads(lock_path.read_text())
    base = MODELS_DIR / name
    lock[name]["derived"] = {
        "tool": tool,
        "source_revision": lock[name]["revision"],
        "files": {str(p.relative_to(base)): sha256_file(p) for p in files},
    }
    lock_path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")


def verify_derived(
    name: str,
    root: Path = MODELS_DIR,
    lock_path: Path = LOCK_PATH,
    only: set[str] | None = None,
) -> None:
    entry = json.loads(lock_path.read_text())[name].get("derived")
    if not entry:
        raise RuntimeError(f"no derived ONNX artifacts recorded for {name}: run the export tool")
    for rel, digest in entry["files"].items():
        if only is not None and rel not in only:
            continue
        p = root / name / rel
        if not p.is_file() or sha256_file(p) != digest:
            raise RuntimeError(f"derived model file failed integrity check: {name}/{rel}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "fetch":
        fetch()
    elif cmd == "verify":
        verify()
        print("models verified")
    else:
        raise SystemExit("usage: python -m retrieval.model_fetch fetch|verify")
