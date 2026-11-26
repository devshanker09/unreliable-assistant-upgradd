"""Hash-chained, append-only audit log (design.md §18, ADR-009, FR-15, Blueprint Gate 13).

* One independent chain per tenant, plus the reserved ``_system`` tenant for operator events.
* ``hash = SHA-256(prev_hash + canonical(event))`` where the canonical (RFC 8785) event is
  ``{event_type, payload, seq, tenant_id}``. ``prev_hash`` of seq 0 is 64 zeros.
* Payloads are an allow-list: each event type names the only fields it may carry, each with a
  structural type (digest, uuid, bounded identifier, enum, int, bool). Unknown event types,
  unknown fields and non-conforming values are REJECTED, never silently dropped or truncated.
  Free text cannot be stored, so raw prompts, document text, credentials and PII have no field to
  live in. Identifier fields are additionally scanned for PII and credential shapes.
* Concurrency: appends to one tenant serialise on that tenant's ``audit_heads`` row lock.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Engine, text

from contracts.base import GENESIS_HASH
from contracts.tools import AuditEvent
from state.canonical import canonical_bytes, sha256_hex
from state.db import SYSTEM_TENANT, check_tenant, tenant_tx
from state.errors import PiiRejected, SchemaRejected
from state.guards import find_pii, has_secret

_SHA = re.compile(r"^[a-f0-9]{64}$")
_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_.:\-]{0,63}$")
_MAX_LIST = 16


def _digest(v: Any) -> str:
    if not isinstance(v, str) or not _SHA.fullmatch(v):
        raise SchemaRejected("bad_digest")
    return v


def _uuid(v: Any) -> str:
    if not isinstance(v, str):
        raise SchemaRejected("bad_uuid")
    try:
        return str(UUID(v))
    except ValueError:
        raise SchemaRejected("bad_uuid") from None


def _ident(v: Any) -> str:
    if not isinstance(v, str) or not _ID.fullmatch(v):
        raise SchemaRejected("bad_identifier")
    if find_pii(v):
        raise PiiRejected("pii_in_identifier")
    if has_secret(v):
        raise PiiRejected("secret_in_identifier")
    return v


def _int(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 1_000_000:
        raise SchemaRejected("bad_int")
    return v


def _bool(v: Any) -> bool:
    if not isinstance(v, bool):
        raise SchemaRejected("bad_bool")
    return v


def _enum(*allowed: str) -> Callable[[Any], str]:
    def check(v: Any) -> str:
        if v not in allowed:
            raise SchemaRejected("bad_enum")
        return str(v)

    return check


def _digest_list(v: Any) -> list[str]:
    if not isinstance(v, list) or len(v) > _MAX_LIST:
        raise SchemaRejected("bad_list")
    return [_digest(x) for x in v]


@dataclass(frozen=True)
class EventSpec:
    fields: dict[str, Callable[[Any], Any]]
    system_only: bool = False  # operator events: only ever written to the _system chain


# The allow-list. Extending it is a code change that goes through review (and CLAUDE.md rule 1).
EVENT_SPECS: dict[str, EventSpec] = {
    # Generic tenant event used by the audit_append tool: a digest of already-redacted content.
    "tenant.event": EventSpec({"subject_digest": _digest}),
    "security.injection_blocked": EventSpec({"subject_digest": _digest, "rule_id": _ident}),
    "security.pii_redacted": EventSpec({"subject_digest": _digest, "kind": _ident, "count": _int}),
    "verification.verdict": EventSpec(
        {
            "subject_digest": _digest,
            "verdict": _enum("APPROVED", "ABSTAINED", "VETOED"),
            "claim_count": _int,
            "chunk_ids": _digest_list,
            "strict_mode": _bool,
        }
    ),
    "approval.created": EventSpec(
        {"approval_id": _uuid, "tool_name": _ident, "args_hash": _digest}
    ),
    "approval.decided": EventSpec(
        {"approval_id": _uuid, "status": _enum("APPROVED", "REJECTED", "EXPIRED")}
    ),
    # Operator events (chain `_system`).
    "system.manifest_verified": EventSpec(
        {"server_name": _ident, "key_id": _ident, "content_sha256": _digest}, system_only=True
    ),
    "system.manifest_rejected": EventSpec(
        {"server_name": _ident, "key_id": _ident, "reason": _ident}, system_only=True
    ),
}


def validate_payload(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    spec = EVENT_SPECS.get(event_type)
    if spec is None:
        raise SchemaRejected("unknown_event_type")
    if not isinstance(payload, dict):
        raise SchemaRejected("payload_not_object")
    unknown = set(payload) - set(spec.fields)
    if unknown:
        raise SchemaRejected("field_not_allow_listed")  # names are not echoed
    missing = set(spec.fields) - set(payload)
    if missing:
        raise SchemaRejected("missing_field")
    return {name: spec.fields[name](payload[name]) for name in spec.fields}


def event_hash(prev_hash: str, tenant_id: str, seq: int, event_type: str, payload: dict) -> str:
    body = {"event_type": event_type, "payload": payload, "seq": seq, "tenant_id": tenant_id}
    return sha256_hex(prev_hash.encode() + canonical_bytes(body))


def append_event(
    engine: Engine, tenant_id: str, event_type: str, payload: dict[str, Any]
) -> AuditEvent:
    """Append one event to the tenant's chain. ``_system`` is accepted only for system events."""
    spec = EVENT_SPECS.get(event_type)
    if spec is None:
        raise SchemaRejected("unknown_event_type")
    is_system = tenant_id == SYSTEM_TENANT
    if spec.system_only != is_system:
        # tenant callers cannot write operator events; operator events never enter tenant chains
        raise SchemaRejected("event_type_not_allowed_for_chain")
    check_tenant(tenant_id, allow_system=True)
    clean = validate_payload(event_type, payload)
    with tenant_tx(engine, tenant_id, allow_system=True) as conn:
        return _append(conn, tenant_id, event_type, clean)


def _append(conn: Connection, tenant_id: str, event_type: str, payload: dict) -> AuditEvent:
    conn.execute(
        text(
            "INSERT INTO audit_heads (tenant_id, last_seq, last_hash) "
            "VALUES (:t, -1, :g) ON CONFLICT (tenant_id) DO NOTHING"
        ),
        {"t": tenant_id, "g": GENESIS_HASH},
    )
    head = conn.execute(
        text(
            "SELECT last_seq, last_hash FROM audit_heads "
            "WHERE tenant_id = :t FOR UPDATE"  # serialises this tenant's chain
        ),
        {"t": tenant_id},
    ).one()
    seq = head.last_seq + 1
    digest = sha256_hex(canonical_bytes(payload))
    h = event_hash(head.last_hash, tenant_id, seq, event_type, payload)
    conn.execute(
        text(
            "INSERT INTO audit_events "
            "(tenant_id, seq, event_type, payload, payload_digest, prev_hash, hash) "
            "VALUES (:t, :s, :e, CAST(:p AS jsonb), :d, :ph, :h)"
        ),
        {
            "t": tenant_id,
            "s": seq,
            "e": event_type,
            "p": canonical_bytes(payload).decode(),
            "d": digest,
            "ph": head.last_hash,
            "h": h,
        },
    )
    conn.execute(
        text("UPDATE audit_heads SET last_seq = :s, last_hash = :h WHERE tenant_id = :t"),
        {"s": seq, "h": h, "t": tenant_id},
    )
    return AuditEvent(
        seq=seq,
        tenant_id=tenant_id,
        event_type=event_type,
        payload_digest=digest,
        prev_hash=head.last_hash,
        hash=h,
    )


@dataclass(frozen=True)
class ChainReport:
    tenant_id: str
    ok: bool
    events: int
    first_bad_seq: int | None = None
    reason: str | None = None  # a label only: never payload content


def verify_chain(engine: Engine, tenant_id: str) -> ChainReport:
    """Recompute one tenant's chain from stored rows. Reports labels and sequence numbers only."""
    check_tenant(tenant_id, allow_system=True)
    with tenant_tx(engine, tenant_id, allow_system=True) as conn:
        rows = conn.execute(
            text(
                "SELECT seq, event_type, payload, payload_digest, prev_hash, hash "
                "FROM audit_events WHERE tenant_id = :t ORDER BY seq"
            ),
            {"t": tenant_id},
        ).all()
        head = conn.execute(
            text("SELECT last_seq, last_hash FROM audit_heads WHERE tenant_id = :t"),
            {"t": tenant_id},
        ).one_or_none()
    prev, expected_seq = GENESIS_HASH, 0
    for r in rows:
        if r.seq != expected_seq:
            return ChainReport(tenant_id, False, len(rows), expected_seq, "sequence_gap")
        if r.prev_hash != prev:
            return ChainReport(tenant_id, False, len(rows), r.seq, "prev_hash_mismatch")
        if r.payload_digest != sha256_hex(canonical_bytes(r.payload)):
            return ChainReport(tenant_id, False, len(rows), r.seq, "payload_digest_mismatch")
        if r.hash != event_hash(prev, tenant_id, r.seq, r.event_type, r.payload):
            return ChainReport(tenant_id, False, len(rows), r.seq, "hash_mismatch")
        prev, expected_seq = r.hash, expected_seq + 1
    if rows and (head is None or head.last_seq != rows[-1].seq or head.last_hash != prev):
        return ChainReport(tenant_id, False, len(rows), rows[-1].seq, "head_mismatch")
    if not rows and head is not None and head.last_seq != -1:
        return ChainReport(tenant_id, False, 0, 0, "events_missing")
    return ChainReport(tenant_id, True, len(rows))
