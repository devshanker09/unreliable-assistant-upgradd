"""``mcp-hybrid-rag`` (design.md §5.7, §6.1): stdio MCP server.

Tool ``hybrid_retrieve``; resource ``rag://chunks/{id}``. Start-up is fail-closed: the signed
manifest is verified first (ADR-013); on failure nothing is served. ``hybrid_retrieve_debug`` (per-
stage scores for the lab) exists only when RAG_DEBUG_TOOL is set outside prod, is not in the signed
manifest and returns ids and scores, never chunk text.

Tenant handling (design D1 for Milestone 4): the server trusts the ``tenant_id`` supplied by the
harness, but enforces it against the shard registry under row-level security on every call. It is
NOT authenticated multi-tenant isolation: the credential-to-tenant mapping (design O-2) does not
exist yet.

Resource tenant (clarification A-47): the URI template ``rag://chunks/{id}`` has no tenant slot, so
the tenant travels as a query parameter: ``rag://chunks/<chunk_hash>?tenant_id=<tenant>``. A missing
tenant is E_RBAC; a chunk id from another tenant resolves to "not found".

stdout carries JSON-RPC only; all logging goes to stderr.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # launched as `uv run mcp_servers/rag_server.py` (mcp_config.json)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
from urllib.parse import parse_qs  # noqa: E402

from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from api.config import Settings  # noqa: E402
from contracts.base import validate_json_args  # noqa: E402
from contracts.tools import HybridRetrieveIn, HybridRetrieveOut  # noqa: E402
from retrieval.pipeline import HybridRetriever  # noqa: E402
from state.errors import StateError  # noqa: E402

log = logging.getLogger("mcp_hybrid_rag")
_HASH = re.compile(r"^[a-f0-9]{64}$")


def _tool_error(exc: Exception) -> ToolError:
    if isinstance(exc, StateError):
        return ToolError(f"{exc.code.value}: {exc.reason}")
    if isinstance(exc, TimeoutError):
        return ToolError("E_MCP_TIMEOUT: deadline_exceeded")
    log.error("rag_internal_error", extra={"error": type(exc).__name__})  # class only, no content
    return ToolError("E_INTERNAL")


def build_server(retriever: HybridRetriever, settings: Settings) -> FastMCP:
    mcp = FastMCP("hybrid-rag")
    deadline_s = settings.rag_timeout_ms / 1000.0

    async def run(fn, *args):
        # The deadline frees the caller; the worker thread finishes in the background (Python
        # cannot cancel a running thread). The abandoned result is discarded.
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(retriever.pool, lambda: fn(*args))
        try:
            return await asyncio.wait_for(fut, deadline_s)
        except Exception as exc:
            raise _tool_error(exc) from None

    def parse(query: str, tenant_id: str, top_k: int, request_id: str) -> HybridRetrieveIn:
        try:
            a = validate_json_args(
                HybridRetrieveIn,
                {"query": query, "tenant_id": tenant_id, "top_k": top_k, "request_id": request_id},
            )
        except ValueError:
            raise ToolError("E_SCHEMA: invalid_arguments") from None  # no echo of the input
        if a.request_id.version != 4:
            raise ToolError("E_SCHEMA: request_id_not_uuid4")
        return a

    @mcp.tool()
    async def hybrid_retrieve(query: str, tenant_id: str, request_id: str, top_k: int = 4) -> dict:
        """3-stage hybrid retrieval inside the caller's tenant shard."""
        a = parse(query, tenant_id, top_k, request_id)
        r = await run(retriever.retrieve, a.tenant_id, a.query, a.top_k)
        out = HybridRetrieveOut(
            chunks=r.chunks,
            top_score=r.top_score,
            abstain=r.abstain,
            stage_ms={k: round(v, 3) for k, v in r.stage_ms.items()},
        )
        return out.model_dump(mode="json")

    @mcp.resource("rag://chunks/{id}")
    async def chunk_resource(id: str) -> str:  # noqa: A002 - parameter name fixed by the URI template
        chunk_id, _, query = id.partition("?")
        tenant = (parse_qs(query).get("tenant_id") or [""])[0]
        if not tenant:
            raise ValueError("E_RBAC: tenant_required")
        if not _HASH.fullmatch(chunk_id):
            raise ValueError("E_SCHEMA: bad_chunk_id")

        def lookup():
            shard = retriever.store.get(tenant)  # registry check + integrity, this tenant only
            i = shard.by_id.get(chunk_id)
            return None if i is None else shard.chunks[i]

        try:
            rec = await run(lookup)
        except ToolError as exc:
            raise ValueError(str(exc)) from None
        if rec is None:
            raise ValueError("not_found")  # identical for "absent" and "another tenant's"
        return json.dumps(
            {
                "chunk_id": rec.chunk_id,
                "tenant_id": rec.tenant_id,
                "source_id": rec.doc_id,
                "title": rec.title,
                "section": rec.section,
                "version": rec.version,
                "date": rec.date,
                "text": rec.text,
            }
        )

    if settings.rag_debug_tool and settings.env != "prod":

        @mcp.tool()
        async def hybrid_retrieve_debug(query: str, tenant_id: str, request_id: str) -> dict:
            """Lab only: per-stage ids and scores (never chunk text), never offered to the LLM."""
            a = parse(query, tenant_id, 4, request_id)
            r = await run(retriever.retrieve, a.tenant_id, a.query, 4, True)
            return {
                "stage_ms": r.stage_ms,
                "top_score": r.top_score,
                "abstain": r.abstain,
                "abstain_emit_ms": r.abstention.emit_ms if r.abstention else None,
                **r.debug,
            }

    return mcp


def main() -> int:
    from mcp_servers.manifest_core import ManifestError
    from mcp_servers.rag_manifest import verify_manifest
    from retrieval.models_onnx import OnnxBiEncoder, OnnxReranker
    from retrieval.shards import ShardResolver, ShardStore
    from state.audit import append_event
    from state.db import SYSTEM_TENANT, make_engine

    settings = Settings()
    logging.basicConfig(level=settings.log_level, stream=sys.stderr)
    if settings.database_url is None:
        log.error("DATABASE_URL is not configured")
        return 78
    engine = make_engine(settings.database_url.get_secret_value(), pool_size=4)
    try:
        try:
            v = verify_manifest(env=settings.env)
        except ManifestError as exc:
            log.error("manifest_rejected", extra={"reason": exc.reason, "key_id": exc.key_id})
            try:  # best effort: refusing to start never depends on the audit write
                append_event(
                    engine,
                    SYSTEM_TENANT,
                    "system.manifest_rejected",
                    {
                        "server_name": "hybrid-rag",
                        "key_id": exc.key_id or "unknown",
                        "reason": exc.reason,
                    },
                )
            except Exception:
                log.error("manifest_rejection_not_audited")
            return 78
        append_event(
            engine,
            SYSTEM_TENANT,
            "system.manifest_verified",
            {"server_name": v.server_name, "key_id": v.key_id, "content_sha256": v.content_sha256},
        )
        embedder = OnnxBiEncoder(settings.models_dir, settings.onnx_precision)
        reranker = OnnxReranker(settings.models_dir, settings.onnx_precision)
        store = ShardStore(
            ShardResolver(engine, settings.indexes_dir),
            embedder.revision,
            settings.shard_cache_max,
            settings.vector_index_type,
        )
        retriever = HybridRetriever(store, embedder, reranker, settings.rag_pool_size)
        build_server(retriever, settings).run(transport="stdio")
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
