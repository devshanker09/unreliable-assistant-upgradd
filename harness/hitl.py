"""Asynchronous human-in-the-loop gate for Tier 3 calls (design.md §10.4, Blueprint Gate 9.4).

A Tier 3 call writes ``PENDING_APPROVAL`` and stops: nothing is executed. The call resumes only when
the caller re-submits the identical call with the ``approval_id`` and the record is ``APPROVED``,
belongs to the same tenant and tool, and carries the same ``args_hash``. Only a hash is stored (no
arguments, which may hold tenant data). Approve/reject is not an MCP tool (design §6.1): it goes
through the approve/reject API (``state.approvals.decide_approval``).

The expiry timeout (design A-34) is configurable; the default of 900 s is a [R] choice.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from sqlalchemy import Engine

from contracts.tools import ApprovalRecord
from state import approvals

DEFAULT_EXPIRY_S = 900.0


class ApprovalStore(Protocol):
    async def create(self, tenant_id: str, tool_name: str, args_hash: str) -> ApprovalRecord: ...
    async def get(self, tenant_id: str, approval_id: UUID) -> ApprovalRecord | None: ...
    async def expire(self, tenant_id: str, approval_id: UUID) -> ApprovalRecord | None: ...


class SqlApprovalStore:
    """Adapter over ``state.approvals`` (synchronous SQLAlchemy) run off the event loop."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    async def create(self, tenant_id: str, tool_name: str, args_hash: str) -> ApprovalRecord:
        return await asyncio.to_thread(
            approvals.create_approval, self._engine, tenant_id, tool_name, args_hash
        )

    async def get(self, tenant_id: str, approval_id: UUID) -> ApprovalRecord | None:
        return await asyncio.to_thread(approvals.get_approval, self._engine, tenant_id, approval_id)

    async def expire(self, tenant_id: str, approval_id: UUID) -> ApprovalRecord | None:
        try:
            return await asyncio.to_thread(
                approvals.decide_approval, self._engine, tenant_id, approval_id, "EXPIRED", "system"
            )
        except Exception:  # lost a race with a human decision: the stored state wins
            return await self.get(tenant_id, approval_id)


class HitlGate:
    def __init__(
        self,
        store: ApprovalStore,
        expiry_s: float = DEFAULT_EXPIRY_S,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._expiry = timedelta(seconds=expiry_s)
        self._now = now

    async def request(self, tenant_id: str, tool_name: str, args_hash: str) -> ApprovalRecord:
        return await self._store.create(tenant_id, tool_name, args_hash)

    async def get(self, tenant_id: str, approval_id: UUID) -> ApprovalRecord | None:
        return await self._store.get(tenant_id, approval_id)

    async def authorize(
        self, tenant_id: str, tool_name: str, args_hash: str, approval_id: UUID
    ) -> str:
        """Return ``"approved"``, ``"pending"`` or ``"denied"``. Anything unclear is denied."""
        record = await self._store.get(tenant_id, approval_id)
        if (
            record is None
            or record.tenant_id != tenant_id
            or record.tool_name != tool_name
            or record.args_hash != args_hash
        ):
            return "denied"  # unknown, other tenant's, or approved for different arguments
        if record.status == "PENDING_APPROVAL":
            if self._now() - record.requested_at > self._expiry:
                await self._store.expire(tenant_id, approval_id)
                return "denied"
            return "pending"
        return "approved" if record.status == "APPROVED" else "denied"
