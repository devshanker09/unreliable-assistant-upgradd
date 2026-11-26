"""Approval records (design.md §6.3, FR Tier-3 HITL). Transitions are one-way from PENDING."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import Engine, text

from contracts.tools import ApprovalRecord
from state.audit import append_event
from state.db import check_tenant, tenant_tx
from state.errors import SchemaRejected

# Constant column list (never user input), so the f-string SQL below is not injectable.
_COLS = "approval_id, tenant_id, tool_name, args_hash, status, requested_at, decided_by, decided_at"


def _record(r) -> ApprovalRecord:
    return ApprovalRecord.model_construct(**r._mapping)


def create_approval(
    engine: Engine, tenant_id: str, tool_name: str, args_hash: str
) -> ApprovalRecord:
    check_tenant(tenant_id)
    approval_id = uuid4()
    with tenant_tx(engine, tenant_id) as conn:
        row = conn.execute(
            text(  # noqa: S608
                "INSERT INTO approvals (approval_id, tenant_id, tool_name, args_hash, status, "
                "requested_at) VALUES (:i, :t, :n, :h, 'PENDING_APPROVAL', :at) "
                f"RETURNING {_COLS}"
            ),
            {
                "i": approval_id,
                "t": tenant_id,
                "n": tool_name,
                "h": args_hash,
                "at": datetime.now(UTC),
            },
        ).one()
    append_event(
        engine,
        tenant_id,
        "approval.created",
        {"approval_id": str(approval_id), "tool_name": tool_name, "args_hash": args_hash},
    )
    return _record(row)


def get_approval(engine: Engine, tenant_id: str, approval_id: UUID) -> ApprovalRecord | None:
    check_tenant(tenant_id)
    with tenant_tx(engine, tenant_id) as conn:
        row = conn.execute(
            text(f"SELECT {_COLS} FROM approvals WHERE tenant_id = :t AND approval_id = :i"),
            {"t": tenant_id, "i": approval_id},
        ).one_or_none()
    return _record(row) if row else None


def decide_approval(
    engine: Engine, tenant_id: str, approval_id: UUID, status: str, decided_by: str
) -> ApprovalRecord:
    """PENDING_APPROVAL -> APPROVED | REJECTED | EXPIRED, once. Not an MCP tool (design §6.1)."""
    check_tenant(tenant_id)
    if status not in {"APPROVED", "REJECTED", "EXPIRED"} or not 1 <= len(decided_by) <= 128:
        raise SchemaRejected("bad_decision")
    with tenant_tx(engine, tenant_id) as conn:
        row = conn.execute(
            text(
                "UPDATE approvals SET status = :s, decided_by = :b, decided_at = :at "
                "WHERE tenant_id = :t AND approval_id = :i AND status = 'PENDING_APPROVAL' "
                f"RETURNING {_COLS}"
            ),
            {
                "s": status,
                "b": decided_by,
                "at": datetime.now(UTC),
                "t": tenant_id,
                "i": approval_id,
            },
        ).one_or_none()
    if row is None:
        raise SchemaRejected("not_pending_or_unknown")
    append_event(
        engine, tenant_id, "approval.decided", {"approval_id": str(approval_id), "status": status}
    )
    return _record(row)
