"""State-store manifest (design.md ADR-013). Thin wrapper over ``mcp_servers.manifest_core``.

The public names below are the Milestone 3 API (unchanged signatures); the algorithm now lives in
the shared core so ``hybrid-rag`` is verified by the same code.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from contracts import tools as contract_tools
from mcp_servers import manifest_core as core
from mcp_servers.manifest_core import (  # noqa: F401  (re-exported public API)
    ROOT,
    TRUST_DIR,
    ManifestError,
    Verified,
    _b64,
    load_private_key,
    public_b64,
    sign,
    signed_bytes,
)

MANIFEST_PATH = ROOT / "manifests" / "state-store.manifest.json"
SERVER_NAME = "state-store"
ARTIFACTS = [
    "mcp_servers/state_store/server.py",
    "mcp_servers/state_store/manifest.py",
    "mcp_servers/manifest_core.py",
    "contracts/tools.py",
    "state/audit.py",
    "state/facts.py",
    "state/approvals.py",
    "state/db.py",
    "state/guards.py",
    "state/keys.py",
    "state/canonical.py",
]
# (tool name, permission tier, input model) per design §6.1/§6.6
TOOLS = [
    ("session_facts_get", "TIER_1_READ", contract_tools.SessionFactsGetIn),
    ("session_facts_put", "TIER_2_COMPUTE", contract_tools.SessionFactsPutIn),
    ("audit_append", "TIER_2_COMPUTE", contract_tools.AuditAppendIn),
    ("approval_create", "TIER_2_COMPUTE", contract_tools.ApprovalCreateIn),
    ("approval_get", "TIER_1_READ", contract_tools.ApprovalGetIn),
]
SPEC = core.ServerSpec(
    SERVER_NAME,
    "0.3.0",
    "streamable-http",
    "mcp_servers/state_store/server.py",
    ARTIFACTS,
    TOOLS,
    MANIFEST_PATH,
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


def _cli(argv: list[str] | None = None) -> int:
    return core.cli(SPEC, argv)


if __name__ == "__main__":
    raise SystemExit(_cli())
