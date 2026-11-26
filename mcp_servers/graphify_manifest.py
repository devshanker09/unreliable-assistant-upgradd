"""Signed manifest spec for ``mcp-graphify-vault`` (design.md ADR-013). CLI: ``python -m
mcp_servers.graphify_manifest {keygen,sign,verify}``.

The committed manifest ``manifests/graphify-vault.manifest.json`` must be signed by a trusted key
(see manifests/trust/); the server refuses to start without a valid one.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from contracts import tools as contract_tools
from mcp_servers import manifest_core as core
from mcp_servers.manifest_core import ROOT, TRUST_DIR, Verified

MANIFEST_PATH = ROOT / "manifests" / "graphify-vault.manifest.json"
ARTIFACTS = [
    "mcp_servers/graphify_server.py",
    "mcp_servers/graphify_manifest.py",
    "mcp_servers/manifest_core.py",
    "contracts/tools.py",
    "vault/__init__.py",
    "vault/notes.py",
    "vault/graph.py",
]
TOOLS = [("graphify_subgraph", "TIER_1_READ", contract_tools.GraphifyIn)]
SPEC = core.ServerSpec(
    "graphify-vault", "0.6.0", "stdio", "mcp_servers/graphify_server.py", ARTIFACTS, TOOLS,
    MANIFEST_PATH,
)  # fmt: skip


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
    sys.exit(core.cli(SPEC))
