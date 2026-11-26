"""Signed MCP manifests, shared core (design.md ADR-013, Blueprint Gate 13): Ed25519, fail-closed.

Generalised in Milestone 4 so every MCP server (state-store, hybrid-rag) uses ONE verifier. Each
server supplies a ``ServerSpec``; the algorithm and failure labels are unchanged from Milestone 3.

Verification order (any failure raises ``ManifestError`` and the server must not start):
canonicalize (RFC 8785, ``signature`` excluded) -> trust-store lookup by ``key_id`` -> key not
revoked (revocation list is itself signed) -> key role allowed for ``ENV`` -> signature ->
manifest validity window and key validity window -> ``min_version_counter`` >= trust-store floor
(anti-rollback) -> artifact SHA-256 recomputed and compared -> tool input-schema SHA-256
recomputed from the live contracts and compared.

The private key is never read by the verifier and never lives in the repository, ``.env`` or an
image: signing happens in the release step with a key path passed on the command line.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from state.canonical import canonical_bytes, sha256_hex

ROOT = Path(__file__).resolve().parents[1]
TRUST_DIR = ROOT / "manifests" / "trust"


@dataclass(frozen=True)
class ServerSpec:
    name: str
    version: str
    transport: str
    entrypoint: str
    artifacts: list[str]
    tools: list[tuple[str, str, type]]  # (tool name, permission tier, input model)
    manifest_path: Path


class ManifestError(Exception):
    """Verification failed. ``reason`` is a label; never key material or file content."""

    def __init__(self, reason: str, key_id: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.key_id = key_id


@dataclass(frozen=True)
class Verified:
    server_name: str
    key_id: str
    content_sha256: str


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def signed_bytes(manifest: dict[str, Any]) -> bytes:
    return canonical_bytes({k: v for k, v in manifest.items() if k != "signature"})


def _schema_sha(model: type) -> str:
    return sha256_hex(canonical_bytes(model.model_json_schema()))


def build_manifest(
    spec: ServerSpec, key_id: str, *, version_counter: int = 1, days: int = 90, root: Path = ROOT
) -> dict:
    now = datetime.now(UTC).replace(microsecond=0)
    return {
        "manifest_version": 1,
        "server_name": spec.name,
        "server_version": spec.version,
        "transport": spec.transport,
        "entrypoint": spec.entrypoint,
        "tools": [
            {"name": n, "tier": t, "input_schema_sha256": _schema_sha(m)} for n, t, m in spec.tools
        ],
        "artifacts": [
            {"path": p, "sha256": sha256_hex((root / p).read_bytes())} for p in spec.artifacts
        ],
        "tenant_scoped": True,
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(days=days)).isoformat(),
        "key_id": key_id,
        "min_version_counter": version_counter,
    }


def sign(manifest: dict, private_key: Ed25519PrivateKey) -> dict:
    return {**manifest, "signature": _b64(private_key.sign(signed_bytes(manifest)))}


def load_private_key(path: Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ManifestError("not_ed25519_key")
    return key


def public_b64(key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    pub = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return _b64(pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def _parse_time(v: Any) -> datetime:
    try:
        t = datetime.fromisoformat(v)
    except (TypeError, ValueError):
        raise ManifestError("bad_timestamp") from None
    if t.tzinfo is None:
        raise ManifestError("bad_timestamp")
    return t


def _verify_sig(pub_b64: str, signature_b64: Any, data: bytes) -> None:
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(pub_b64, validate=True)).verify(
            base64.b64decode(signature_b64, validate=True), data
        )
    except (InvalidSignature, ValueError, TypeError):
        raise ManifestError("bad_signature") from None


def _load_json(path: Path, reason: str) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise ManifestError(reason) from None
    if not isinstance(data, dict):
        raise ManifestError(reason)
    return data


def _key_ok(key: dict, env: str, now: datetime, key_id: str) -> None:
    if key.get("role") == "dev" and env == "prod":
        raise ManifestError("dev_key_in_prod", key_id)
    if key.get("role") not in {"dev", "prod"}:
        raise ManifestError("bad_key_role", key_id)
    if not (_parse_time(key.get("not_before")) <= now <= _parse_time(key.get("not_after"))):
        raise ManifestError("key_outside_validity", key_id)


def verify_manifest(
    spec: ServerSpec,
    manifest_path: Path | None = None,
    trust_dir: Path = TRUST_DIR,
    *,
    env: str = "dev",
    now: datetime | None = None,
    root: Path = ROOT,
) -> Verified:
    now = now or datetime.now(UTC)
    manifest = _load_json(manifest_path or spec.manifest_path, "manifest_unreadable")
    key_id = manifest.get("key_id") if isinstance(manifest.get("key_id"), str) else None
    try:
        if not key_id or "signature" not in manifest:
            raise ManifestError("unsigned_or_no_key_id", key_id)
        if manifest.get("server_name") != spec.name:
            raise ManifestError("server_name_mismatch", key_id)  # a manifest for another server
        trust = _load_json(trust_dir / "trust.json", "trust_store_unreadable")
        keys = {k.get("key_id"): k for k in trust.get("keys", []) if isinstance(k, dict)}
        key = keys.get(key_id)
        if key is None:
            raise ManifestError("unknown_key_id", key_id)

        # revocation list: signed by a trusted, non-revoked key; missing or invalid = fail closed
        rev = _load_json(trust_dir / "revocations.json", "revocations_unreadable")
        signer = keys.get(rev.get("key_id"))
        if signer is None:
            raise ManifestError("revocations_unknown_signer", key_id)
        _verify_sig(
            signer["public_key_b64"],
            rev.get("signature"),
            canonical_bytes({k: v for k, v in rev.items() if k != "signature"}),
        )
        revoked = set(rev.get("revoked_key_ids", []))
        if key_id in revoked or rev.get("key_id") in revoked:
            raise ManifestError("key_revoked", key_id)

        _key_ok(key, env, now, key_id)
        _verify_sig(key["public_key_b64"], manifest["signature"], signed_bytes(manifest))

        if not (
            _parse_time(manifest.get("issued_at")) <= now < _parse_time(manifest.get("expires_at"))
        ):
            raise ManifestError("manifest_outside_validity", key_id)
        floor = trust.get("min_version_counter", {}).get(spec.name)
        counter = manifest.get("min_version_counter")
        if (
            not isinstance(floor, int)
            or isinstance(counter, bool)
            or not isinstance(counter, int)
            or counter < floor
        ):
            raise ManifestError("rollback_or_missing_counter", key_id)

        for art in manifest.get("artifacts", []):
            path = (root / str(art.get("path", ""))).resolve()
            if root.resolve() not in path.parents:
                raise ManifestError("artifact_path_escape", key_id)
            try:
                actual = sha256_hex(path.read_bytes())
            except OSError:
                raise ManifestError("artifact_missing", key_id) from None
            if actual != art.get("sha256"):
                raise ManifestError("artifact_digest_mismatch", key_id)
        if not manifest.get("artifacts"):
            raise ManifestError("no_artifacts", key_id)

        declared = {t.get("name"): t for t in manifest.get("tools", []) if isinstance(t, dict)}
        if set(declared) != {n for n, _, _ in spec.tools}:
            raise ManifestError("tool_set_mismatch", key_id)
        for name, tier, model in spec.tools:
            if declared[name].get("tier") != tier or declared[name].get(
                "input_schema_sha256"
            ) != _schema_sha(model):
                raise ManifestError("tool_schema_mismatch", key_id)
    except ManifestError as exc:
        exc.key_id = exc.key_id or key_id
        raise
    return Verified(str(manifest.get("server_name")), key_id, sha256_hex(signed_bytes(manifest)))


# --------------------------- release-step CLI -----------------------------------------------
def cli(spec: ServerSpec, argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="manifest")
    sub = ap.add_subparsers(dest="cmd", required=True)
    kg = sub.add_parser("keygen", help="write a new private key (0600) and print the public key")
    kg.add_argument("--out", type=Path, required=True)
    sg = sub.add_parser("sign", help=f"build and sign the {spec.name} manifest")
    sg.add_argument("--key", type=Path, required=True)
    sg.add_argument("--key-id", required=True)
    sg.add_argument("--version-counter", type=int, default=1)
    sr = sub.add_parser("sign-revocations", help="sign manifests/trust/revocations.json")
    sr.add_argument("--key", type=Path, required=True)
    sr.add_argument("--key-id", required=True)
    sr.add_argument("--revoke", action="append", default=[], help="key_id to revoke (repeatable)")
    sub.add_parser("verify", help=f"verify the committed {spec.name} manifest (exit 1 on failure)")
    a = ap.parse_args(argv)
    if a.cmd == "keygen":
        fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        key = Ed25519PrivateKey.generate()
        with os.fdopen(fd, "wb") as f:
            f.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        print(public_b64(key))
        return 0
    if a.cmd == "sign-revocations":
        body = {
            "revoked_key_ids": sorted(a.revoke),
            "issued_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
            "key_id": a.key_id,
        }
        out = {**body, "signature": _b64(load_private_key(a.key).sign(canonical_bytes(body)))}
        (TRUST_DIR / "revocations.json").write_text(
            json.dumps(out, indent=2, sort_keys=True) + "\n"
        )
        print(f"signed revocations ({len(a.revoke)} revoked)")
        return 0
    if a.cmd == "sign":
        key = load_private_key(a.key)
        signed = sign(build_manifest(spec, a.key_id, version_counter=a.version_counter), key)
        spec.manifest_path.write_text(json.dumps(signed, indent=2, sort_keys=True) + "\n")
        print(f"signed {spec.manifest_path.name} key_id={a.key_id}")
        return 0
    try:
        v = verify_manifest(spec, env=os.environ.get("ENV", "dev"))
    except ManifestError as exc:
        print(f"FAIL {exc.reason}", file=sys.stderr)
        return 1
    print(f"OK server={v.server_name} key_id={v.key_id} content_sha256={v.content_sha256}")
    return 0
