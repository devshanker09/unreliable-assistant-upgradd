"""``mcp-state-store`` (design.md §6.1): Streamable HTTP MCP server, tenant scoped.

Tools: session_facts_get, session_facts_put, audit_append, approval_create, approval_get.
Startup order is fail-closed: verify the signed manifest first (ADR-013); on any failure write a
``_system`` audit event when the database is reachable, then exit without serving.

Known gap (design O-2, open until the credential->tenant mapping exists): this server trusts the
``tenant_id`` the calling harness supplies and has no caller authentication of its own. It binds to
127.0.0.1 only. Do not expose it beyond the host until O-2 is resolved.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any
from uuid import UUID

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from redis import Redis

from api.config import Settings
from contracts.base import validate_json_args
from contracts.tools import (
    ApprovalCreateIn,
    ApprovalCreateOut,
    ApprovalGetIn,
    ApprovalGetOut,
    AuditAppendIn,
    AuditAppendOut,
    SessionFactsGetIn,
    SessionFactsGetOut,
    SessionFactsPutIn,
    SessionFactsPutOut,
)
from mcp_servers.state_store.manifest import ManifestError, verify_manifest
from state import approvals, facts
from state.audit import append_event
from state.db import SYSTEM_TENANT, make_engine
from state.errors import StateError

log = logging.getLogger("mcp_state_store")


def _wrap(fn):
    """Run a blocking store call off the event loop; map domain errors to MCP tool errors."""

    async def run(*a: Any, **kw: Any):
        try:
            return await anyio.to_thread.run_sync(lambda: fn(*a, **kw))
        except StateError as exc:
            raise ToolError(f"{exc.code.value}: {exc.reason}") from None
        except ToolError:
            raise
        except Exception:
            log.exception("state_store_internal_error")
            raise ToolError("E_INTERNAL") from None

    return run


def build_server(settings: Settings, host: str = "127.0.0.1", port: int = 8081) -> FastMCP:
    if settings.database_url is None:
        raise RuntimeError("DATABASE_URL is not configured")
    engine = make_engine(settings.database_url.get_secret_value())
    redis = (
        Redis.from_url(settings.redis_url.get_secret_value(), socket_timeout=1.0)
        if settings.redis_url
        else None
    )
    mcp = FastMCP("state-store", host=host, port=port, streamable_http_path="/mcp")

    @mcp.tool()
    async def session_facts_get(session_id: UUID, tenant_id: str, key: str | None = None) -> dict:
        """Read session facts for one tenant's session."""
        a = validate_json_args(
            SessionFactsGetIn, {"session_id": str(session_id), "tenant_id": tenant_id, "key": key}
        )
        rows = await _wrap(facts.get_facts)(engine, redis, a.tenant_id, a.session_id, a.key)
        return SessionFactsGetOut(facts=rows).model_dump(mode="json")

    @mcp.tool()
    async def session_facts_put(fact: dict) -> dict:
        """Store a session fact. Writes containing detectable PII or credentials are rejected."""
        a = validate_json_args(SessionFactsPutIn, {"fact": fact})
        await _wrap(facts.put_fact)(engine, redis, a.fact)
        return SessionFactsPutOut(stored=True).model_dump()

    @mcp.tool()
    async def audit_append(tenant_id: str, event_type: str, payload_digest: str) -> dict:
        """Append a digest-only event to the tenant's hash chain (``tenant.event`` type)."""
        a = validate_json_args(
            AuditAppendIn,
            {"tenant_id": tenant_id, "event_type": event_type, "payload_digest": payload_digest},
        )
        if a.tenant_id == SYSTEM_TENANT:
            raise ToolError("E_RBAC: reserved_tenant")
        # The wire contract carries only a digest, so only the generic event type is reachable here.
        if a.event_type != "tenant.event":
            raise ToolError("E_SCHEMA: event_type_not_allowed_for_tool")
        ev = await _wrap(append_event)(
            engine, a.tenant_id, a.event_type, {"subject_digest": a.payload_digest}
        )
        return AuditAppendOut(event=ev).model_dump(mode="json")

    @mcp.tool()
    async def approval_create(tenant_id: str, tool_name: str, args_hash: str) -> dict:
        """Create a PENDING_APPROVAL record for a Tier 3 call."""
        a = validate_json_args(
            ApprovalCreateIn,
            {"tenant_id": tenant_id, "tool_name": tool_name, "args_hash": args_hash},
        )
        rec = await _wrap(approvals.create_approval)(engine, a.tenant_id, a.tool_name, a.args_hash)
        return ApprovalCreateOut(approval=rec).model_dump(mode="json")

    @mcp.tool()
    async def approval_get(approval_id: UUID, tenant_id: str) -> dict:
        """Fetch an approval record. Another tenant's id returns null, never its data."""
        a = validate_json_args(
            ApprovalGetIn, {"approval_id": str(approval_id), "tenant_id": tenant_id}
        )
        rec = await _wrap(approvals.get_approval)(engine, a.tenant_id, a.approval_id)
        return ApprovalGetOut(approval=rec).model_dump(mode="json")

    return mcp


def main() -> int:
    settings = Settings()
    logging.basicConfig(level=settings.log_level)
    try:
        verified = verify_manifest(env=settings.env)
    except ManifestError as exc:
        log.error("manifest_rejected", extra={"reason": exc.reason, "key_id": exc.key_id})
        engine = None
        try:  # best effort: the refusal to start does not depend on the audit write
            if settings.database_url is not None:
                engine = make_engine(settings.database_url.get_secret_value(), pool_size=1)
                append_event(
                    engine,
                    SYSTEM_TENANT,
                    "system.manifest_rejected",
                    {
                        "server_name": "state-store",
                        "key_id": exc.key_id or "unknown",
                        "reason": exc.reason,
                    },
                )
        except Exception:
            log.error("manifest_rejection_not_audited")
        finally:
            if engine is not None:
                engine.dispose()
        return 78  # EX_CONFIG: server did not start
    engine = make_engine(settings.database_url.get_secret_value(), pool_size=1)
    append_event(
        engine,
        SYSTEM_TENANT,
        "system.manifest_verified",
        {
            "server_name": verified.server_name,
            "key_id": verified.key_id,
            "content_sha256": verified.content_sha256,
        },
    )
    engine.dispose()
    port = int(os.environ.get("STATE_STORE_PORT", "8081"))
    build_server(settings, port=port).run(transport="streamable-http")
    return 0


if __name__ == "__main__":
    sys.exit(main())
