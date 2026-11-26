"""Audit allow-list, PII/credential guards and tenant keys (no database needed)."""

from __future__ import annotations

import pytest

from state.audit import EVENT_SPECS, event_hash, validate_payload
from state.canonical import canonical_bytes, sha256_hex
from state.db import check_tenant
from state.errors import PiiRejected, SchemaRejected, TenantScopeError
from state.guards import find_pii, has_secret
from state.keys import tenant_key

D = "a" * 64


def test_allow_listed_payload_accepted():
    assert validate_payload("tenant.event", {"subject_digest": D}) == {"subject_digest": D}


@pytest.mark.parametrize(
    "payload",
    [
        {"subject_digest": D, "prompt": "raw user prompt"},  # extra field
        {"subject_digest": D, "api_key": "sk-abcdefghijklmnop"},
        {},  # missing
        {"subject_digest": "not-a-digest"},
        {"subject_digest": "A" * 64},  # uppercase hex
    ],
)
def test_unlisted_or_malformed_payload_rejected_not_dropped(payload):
    with pytest.raises(SchemaRejected):
        validate_payload("tenant.event", payload)


def test_unknown_event_type_rejected():
    with pytest.raises(SchemaRejected):
        validate_payload("free.form", {"subject_digest": D})


def test_free_text_has_no_field_to_live_in():
    for spec in EVENT_SPECS.values():
        assert not any("text" in f or "prompt" in f or "content" == f for f in spec.fields)


@pytest.mark.parametrize(
    "bad", ["ssn-123-45-6789", "sk-abcdefghijklmnop1234", "has space", "a@b.com"]
)
def test_identifier_fields_reject_pii_secrets_and_free_text(bad):
    with pytest.raises((PiiRejected, SchemaRejected)):
        validate_payload("security.injection_blocked", {"subject_digest": D, "rule_id": bad})


def test_verdict_enum_and_digest_list_bounds():
    ok = {
        "subject_digest": D,
        "verdict": "APPROVED",
        "claim_count": 3,
        "chunk_ids": [D],
        "strict_mode": True,
    }
    assert validate_payload("verification.verdict", ok)["claim_count"] == 3
    with pytest.raises(SchemaRejected):
        validate_payload("verification.verdict", {**ok, "verdict": "maybe"})
    with pytest.raises(SchemaRejected):
        validate_payload("verification.verdict", {**ok, "chunk_ids": [D] * 17})
    with pytest.raises(SchemaRejected):
        validate_payload("verification.verdict", {**ok, "claim_count": True})  # bool is not int


def test_hash_is_sha256_prev_plus_canonical_event():
    h = event_hash("0" * 64, "t1", 0, "tenant.event", {"subject_digest": D})
    body = {
        "event_type": "tenant.event",
        "payload": {"subject_digest": D},
        "seq": 0,
        "tenant_id": "t1",
    }
    assert h == sha256_hex(b"0" * 64 + canonical_bytes(body))
    assert h != event_hash("0" * 64, "t2", 0, "tenant.event", {"subject_digest": D})  # tenant bound
    assert h != event_hash("1" * 64, "t1", 0, "tenant.event", {"subject_digest": D})  # prev bound


@pytest.mark.parametrize(
    "text", ["mail me at jane.doe@example.com", "call +1 415 555 0132", "SSN 123-45-6789"]
)
def test_pii_detected(text):
    assert find_pii(text)


@pytest.mark.parametrize(
    "text",
    [
        "sk-abcdefghijklmnop1234",
        "Authorization: Bearer abcdefghijklmnopqrstuvwx",
        "password=hunter2hunter2",
        "postgresql://u:pw123456@host/db",
        "-----BEGIN PRIVATE KEY-----",
    ],
)
def test_credentials_detected(text):
    assert has_secret(text)


def test_clean_text_passes():
    assert not find_pii("preferred tier is Enterprise") and not has_secret("preferred tier")


def test_oversize_input_fails_closed():
    assert find_pii("x" * 30_000) == ["INPUT_TOO_LONG"]


def test_tenant_validation_and_reserved_system():
    assert check_tenant("acme-1") == "acme-1"
    for bad in ["", "a b", "a:b", "x" * 65, "ten/ant", "_system"]:
        with pytest.raises(TenantScopeError):
            check_tenant(bad)
    assert check_tenant("_system", allow_system=True) == "_system"


def test_redis_keys_are_tenant_prefixed_and_unforgeable():
    assert tenant_key("acme", "facts", "s1") == "t:acme:facts:s1"
    with pytest.raises(ValueError):
        tenant_key("acme", "facts:t:other:x")  # ':' in a part would forge another tenant's key
    with pytest.raises(TenantScopeError):
        tenant_key("_system", "x")
