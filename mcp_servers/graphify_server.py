"""``mcp-graphify-vault`` (design.md §6.1, Gate 17): stdio MCP server.

Tool ``graphify_subgraph`` (anchor + depth <= 2); resource ``vault://notes/{id}``. Start-up is
fail-closed on the signed manifest (ADR-013). Every call is scoped to one tenant's vault directory;
the tenant graph is built from that directory only, so a traversal cannot reach another tenant.

Resource tenant (same convention as rag://, A-47): ``vault://notes/<id>?tenant_id=<tenant>``; a
missing tenant is E_RBAC, an id from another tenant is "not found". stdout carries JSON-RPC only.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # launched as `uv run mcp_servers/graphify_server.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
from urllib.parse import parse_qs  # noqa: E402

from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from contracts.base import validate_json_args  # noqa: E402
from contracts.tools import GraphifyIn  # noqa: E402
from vault.graph import TenantGraph, build_tenant_graph  # noqa: E402

log = logging.getLogger("mcp_graphify_vault")
_TENANT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class VaultStore:
    """Lazy per-tenant graphs. The tenant id is validated before it touches the filesystem."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._graphs: dict[str, TenantGraph] = {}

    def get(self, tenant_id: str) -> TenantGraph:
        if not _TENANT.fullmatch(tenant_id):
            raise ToolError("E_SCHEMA: bad_tenant")
        if tenant_id not in self._graphs:
            if not (self._root / tenant_id).is_dir():
                raise ToolError("E_RBAC: unknown_tenant")
            self._graphs[tenant_id] = build_tenant_graph(self._root, tenant_id)
        return self._graphs[tenant_id]


def build_server(store: VaultStore) -> FastMCP:
    mcp = FastMCP("graphify-vault")

    @mcp.tool()
    async def graphify_subgraph(anchor: str, tenant_id: str, depth: int = 2) -> dict:
        """Anchor note plus its neighbours up to ``depth`` (<= 2) inside the caller's tenant."""
        try:
            a = validate_json_args(
                GraphifyIn, {"anchor": anchor, "tenant_id": tenant_id, "depth": depth}
            )
        except ValueError:
            raise ToolError("E_SCHEMA: invalid_arguments") from None  # no echo of the input
        return store.get(a.tenant_id).subgraph(a.anchor, a.depth).model_dump(mode="json")

    @mcp.resource("vault://notes/{id}")
    async def note_resource(id: str) -> str:  # noqa: A002 - name fixed by the URI template
        note_id, _, query = id.partition("?")
        tenant = (parse_qs(query).get("tenant_id") or [""])[0]
        if not tenant:
            raise ValueError("E_RBAC: tenant_required")
        try:
            note = store.get(tenant).notes.get(note_id)
        except ToolError as exc:
            raise ValueError(str(exc)) from None
        if note is None:
            raise ValueError("not_found")  # same for "absent" and "another tenant's"
        return json.dumps(
            {
                "id": note.id,
                "title": note.title,
                "domain": note.domain,
                "risk_tier": note.risk_tier,
                "version": note.version,
                "body": note.body,
            }  # fmt: skip
        )

    return mcp


def main() -> int:
    from api.config import Settings
    from mcp_servers.graphify_manifest import verify_manifest
    from mcp_servers.manifest_core import ROOT, ManifestError

    settings = Settings()
    logging.basicConfig(level=settings.log_level, stream=sys.stderr)
    try:
        verify_manifest(env=settings.env)
    except ManifestError as exc:
        log.error("manifest_rejected", extra={"reason": exc.reason, "key_id": exc.key_id})
        return 78
    build_server(VaultStore(ROOT / "knowledge_vault")).run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
