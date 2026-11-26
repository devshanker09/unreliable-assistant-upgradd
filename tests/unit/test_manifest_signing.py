"""ADR-013: Ed25519 signed manifests, fail-closed verification (no database needed)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mcp_servers.state_store import manifest as m
from state.canonical import canonical_bytes

NOW = datetime.now(UTC)


class Env:
    def __init__(self, tmp: Path) -> None:
        self.root = tmp / "root"
        self.trust = tmp / "trust"
        self.trust.mkdir()
        for p in m.ARTIFACTS:
            f = self.root / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"# {p}\n")
        self.key = Ed25519PrivateKey.generate()
        self.key_id = "k1"
        self.path = tmp / "manifest.json"
        self.write_trust()
        self.write_revocations()
        self.write_manifest()

    def write_trust(self, **over) -> None:
        key = {
            "key_id": self.key_id,
            "role": "dev",
            "public_key_b64": m.public_b64(self.key),
            "not_before": (NOW - timedelta(days=1)).isoformat(),
            "not_after": (NOW + timedelta(days=30)).isoformat(),
        }
        key.update(over)
        (self.trust / "trust.json").write_text(
            json.dumps({"keys": [key], "min_version_counter": {"state-store": 1}})
        )

    def write_revocations(self, revoked=(), signer=None) -> None:
        body = {
            "revoked_key_ids": list(revoked),
            "issued_at": NOW.isoformat(),
            "key_id": self.key_id,
        }
        sig = m._b64((signer or self.key).sign(canonical_bytes(body)))
        (self.trust / "revocations.json").write_text(json.dumps({**body, "signature": sig}))

    def write_manifest(self, mutate=None, key=None, counter=1) -> None:
        man = m.build_manifest(self.key_id, version_counter=counter, root=self.root)
        if mutate:
            mutate(man)
        self.path.write_text(json.dumps(m.sign(man, key or self.key)))

    def verify(self, env="dev", now=None):
        return m.verify_manifest(self.path, self.trust, env=env, now=now, root=self.root)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def fails(e: Env, reason: str, **kw) -> None:
    with pytest.raises(m.ManifestError) as ei:
        e.verify(**kw)
    assert ei.value.reason == reason


def test_valid_manifest_verifies(env):
    v = env.verify()
    assert v.server_name == "state-store" and v.key_id == "k1" and len(v.content_sha256) == 64


def test_committed_manifest_verifies():
    """The repository's own signed manifest must verify against its trust store."""
    assert m.verify_manifest(env="dev").key_id


def test_tampered_manifest_field_fails(env):
    d = json.loads(env.path.read_text())
    d["tenant_scoped"] = False
    env.path.write_text(json.dumps(d))
    fails(env, "bad_signature")


def test_unsigned_fails(env):
    d = json.loads(env.path.read_text())
    del d["signature"]
    env.path.write_text(json.dumps(d))
    fails(env, "unsigned_or_no_key_id")


def test_signature_by_other_key_fails(env):
    env.write_manifest(key=Ed25519PrivateKey.generate())
    fails(env, "bad_signature")


def test_unknown_key_id_fails(env):
    env.write_manifest(mutate=lambda man: man.update(key_id="nope"))
    fails(env, "unknown_key_id")


def test_artifact_modified_fails(env):
    (env.root / m.ARTIFACTS[0]).write_text("# tampered\n")
    fails(env, "artifact_digest_mismatch")


def test_artifact_missing_fails(env):
    (env.root / m.ARTIFACTS[0]).unlink()
    fails(env, "artifact_missing")


def test_artifact_path_escape_fails(env):
    env.write_manifest(
        mutate=lambda man: man["artifacts"].append({"path": "../x", "sha256": "0" * 64})
    )
    fails(env, "artifact_path_escape")


def test_expired_manifest_fails(env):
    env.write_trust(not_after=(NOW + timedelta(days=400)).isoformat())
    fails(env, "manifest_outside_validity", now=NOW + timedelta(days=100))


def test_manifest_not_yet_valid_fails(env):
    env.write_manifest(
        mutate=lambda man: man.update(issued_at=(NOW + timedelta(days=1)).isoformat())
    )
    fails(env, "manifest_outside_validity")


def test_key_outside_validity_fails(env):
    env.write_trust(not_after=(NOW - timedelta(hours=1)).isoformat())
    fails(env, "key_outside_validity")


def test_rollback_below_counter_floor_fails(env):
    t = json.loads((env.trust / "trust.json").read_text())
    t["min_version_counter"]["state-store"] = 5
    (env.trust / "trust.json").write_text(json.dumps(t))
    fails(env, "rollback_or_missing_counter")


def test_dev_key_rejected_in_prod_and_prod_key_accepted(env):
    fails(env, "dev_key_in_prod", env="prod")
    env.write_trust(role="prod")
    assert env.verify(env="prod").key_id == "k1"


def test_revoked_key_fails(env):
    env.write_revocations(revoked=["k1"])
    fails(env, "key_revoked")


def test_revocation_list_with_bad_signature_fails_closed(env):
    env.write_revocations(signer=Ed25519PrivateKey.generate())
    fails(env, "bad_signature")


def test_missing_revocation_list_fails_closed(env):
    (env.trust / "revocations.json").unlink()
    fails(env, "revocations_unreadable")


def test_missing_trust_store_fails_closed(env):
    (env.trust / "trust.json").unlink()
    fails(env, "trust_store_unreadable")


def test_garbage_manifest_fails_closed(env):
    env.path.write_text("not json")
    fails(env, "manifest_unreadable")


def test_tool_schema_drift_fails(env):
    def mutate(man):
        man["tools"][0]["input_schema_sha256"] = "1" * 64

    env.write_manifest(mutate=mutate)
    fails(env, "tool_schema_mismatch")


def test_tool_removed_fails(env):
    env.write_manifest(mutate=lambda man: man["tools"].pop())
    fails(env, "tool_set_mismatch")


def test_canonicalization_ignores_key_order_and_whitespace(env):
    d = json.loads(env.path.read_text())
    env.path.write_text(json.dumps(dict(reversed(list(d.items()))), indent=4))
    assert env.verify().key_id == "k1"
