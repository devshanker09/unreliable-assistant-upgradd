"""hybrid-rag manifest: same verifier as state-store (shared core), server-specific checks."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mcp_servers import manifest_core as core
from mcp_servers import rag_manifest as rm
from mcp_servers.state_store import manifest as sm
from state.canonical import canonical_bytes

NOW = datetime.now(UTC)


def test_committed_manifests_verify_for_their_own_server_only():
    assert rm.verify_manifest().server_name == "hybrid-rag"
    assert sm.verify_manifest().server_name == "state-store"
    with pytest.raises(core.ManifestError) as ei:  # state-store manifest presented as hybrid-rag
        rm.verify_manifest(sm.MANIFEST_PATH)
    assert ei.value.reason == "server_name_mismatch"
    with pytest.raises(core.ManifestError) as ei:
        sm.verify_manifest(rm.MANIFEST_PATH)
    assert ei.value.reason == "server_name_mismatch"


def test_model_lock_is_a_signed_artifact_and_tools_exclude_the_debug_tool():
    assert "models.lock.json" in rm.ARTIFACTS
    assert [t[0] for t in rm.TOOLS] == [
        "hybrid_retrieve"
    ]  # hybrid_retrieve_debug is never signed in


def test_dev_key_is_rejected_in_prod_for_hybrid_rag():
    with pytest.raises(core.ManifestError) as ei:
        rm.verify_manifest(env="prod")
    assert ei.value.reason == "dev_key_in_prod"


@pytest.fixture
def sandbox(tmp_path):
    root, trust = tmp_path / "root", tmp_path / "trust"
    trust.mkdir()
    for p in rm.ARTIFACTS:
        f = root / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"# {p}\n")
    key = Ed25519PrivateKey.generate()
    (trust / "trust.json").write_text(
        json.dumps(
            {
                "keys": [
                    {
                        "key_id": "k1",
                        "role": "dev",
                        "public_key_b64": core.public_b64(key),
                        "not_before": (NOW - timedelta(days=1)).isoformat(),
                        "not_after": (NOW + timedelta(days=30)).isoformat(),
                    }
                ],
                "min_version_counter": {"hybrid-rag": 1},
            }
        )
    )
    body = {"revoked_key_ids": [], "issued_at": NOW.isoformat(), "key_id": "k1"}
    (trust / "revocations.json").write_text(
        json.dumps({**body, "signature": core._b64(key.sign(canonical_bytes(body)))})
    )
    path = tmp_path / "m.json"
    path.write_text(json.dumps(core.sign(rm.build_manifest("k1", root=root), key)))
    return root, trust, path


def test_sandbox_manifest_verifies_then_each_tamper_fails(sandbox):
    root, trust, path = sandbox
    assert rm.verify_manifest(path, trust, root=root).key_id == "k1"
    (root / "models.lock.json").write_text('{"bge": "other revision"}')  # swapped model pin
    with pytest.raises(core.ManifestError) as ei:
        rm.verify_manifest(path, trust, root=root)
    assert ei.value.reason == "artifact_digest_mismatch"


def test_retrieval_code_change_is_detected(sandbox):
    root, trust, path = sandbox
    (root / "retrieval/shards.py").write_text("# tenant check removed\n")
    with pytest.raises(core.ManifestError) as ei:
        rm.verify_manifest(path, trust, root=root)
    assert ei.value.reason == "artifact_digest_mismatch"


def test_extra_tool_in_manifest_is_rejected(sandbox):
    root, trust, path = sandbox
    d = json.loads(path.read_text())
    d["tools"].append(
        {"name": "hybrid_retrieve_debug", "tier": "TIER_1_READ", "input_schema_sha256": "0" * 64}
    )
    path.write_text(json.dumps(d))
    with pytest.raises(core.ManifestError):  # signature breaks first; either way it fails closed
        rm.verify_manifest(path, trust, root=root)


def test_manifest_paths_are_inside_the_repo():
    assert Path(rm.MANIFEST_PATH).parent == core.ROOT / "manifests"
