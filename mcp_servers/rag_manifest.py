"""Signed manifest spec for ``mcp-hybrid-rag`` (design.md ADR-013).

CLI: ``python -m mcp_servers.rag_manifest``.

``models.lock.json`` is an artifact, so the pinned model revisions and digests are covered by the
signature; the model files themselves are checked against that lock at load time.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from contracts import tools as contract_tools
from mcp_servers import manifest_core as core
from mcp_servers.manifest_core import ROOT, TRUST_DIR, Verified

MANIFEST_PATH = ROOT / "manifests" / "hybrid-rag.manifest.json"
ARTIFACTS = [
    "mcp_servers/rag_server.py",
    "mcp_servers/rag_manifest.py",
    "mcp_servers/manifest_core.py",
    "contracts/tools.py",
    "models.lock.json",
    "retrieval/abstain.py",
    "retrieval/bm25.py",
    "retrieval/chunking.py",
    "retrieval/index.py",
    "retrieval/model_fetch.py",
    "retrieval/models_onnx.py",
    "retrieval/pipeline.py",
    "retrieval/rrf.py",
    "retrieval/shards.py",
    "retrieval/text.py",
    "state/db.py",
]
TOOLS = [("hybrid_retrieve", "TIER_1_READ", contract_tools.HybridRetrieveIn)]
SPEC = core.ServerSpec(
    "hybrid-rag", "0.4.0", "stdio", "mcp_servers/rag_server.py", ARTIFACTS, TOOLS, MANIFEST_PATH
)


def build_manifest(
    key_id: str, *, version_counter: int = 1, days: int = 90, root: Path = ROOT
) -> dict:
    return core.build_manifest(SPEC, key_id, version_counter=version_counter, days=days, root=root)


def verify_manifest(
    manifest_path: Path = MANIFEST_PATH,
    trust_dir: Path = TRUST_DIR,
    *,
    env: str = "dev",
    now: datetime | None = None,
    root: Path = ROOT,
) -> Verified:
    return core.verify_manifest(SPEC, manifest_path, trust_dir, env=env, now=now, root=root)


if __name__ == "__main__":
    raise SystemExit(core.cli(SPEC))
