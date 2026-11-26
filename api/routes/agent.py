"""``POST /api/v1/agent/query`` (design.md §6.8, Gate 15).

Authentication is NOT implemented (design A-36 / O-2): the ``X-Tenant-ID`` header stands in for the
authenticated principal and must equal the body's ``tenant_id``, otherwise 403 (E_RBAC). Anyone who
can reach the endpoint can choose a tenant, so this is not tenant isolation against a hostile
caller; do not expose it beyond a trusted network until credential-to-tenant mapping exists.
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from api.errors import AppError
from api.logging import trace_id_var
from contracts.errors import ErrorCode
from contracts.tools import AgentQueryIn, AgentQueryOut

router = APIRouter(prefix="/api/v1/agent", tags=["agent"])


@router.post("/query", response_model=AgentQueryOut)
async def query(body: AgentQueryIn, request: Request) -> AgentQueryOut:
    service = getattr(request.app.state, "agent", None)
    if service is None:
        raise AppError("Agent is not configured", code=ErrorCode.E_INTERNAL, detail="no_agent")
    header = request.headers.get("x-tenant-id")
    if header is None or header != body.tenant_id:
        raise AppError("Forbidden", code=ErrorCode.E_RBAC, detail="tenant_header_mismatch")
    return await service.handle(body, trace_id_var.get())
