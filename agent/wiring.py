"""Composition root: assemble the harness, loop, verifier and graph into an ``AgentService``.

Everything is injected so tests (and the workbench) can swap fakes for the MCP host, the LLM and
the models. ``build_default`` loads the real local models and so is only used by the running API.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from agent.execution import ExecutionSubagent
from agent.graph import build_graph
from agent.reasoner import RetrievalReasoner
from agent.service import ROLE, AgentService
from agent.triage import TriageClassifier
from agent.verifier import BiEncoderRelevance, Relevance, VerificationSubagent
from api.llm.base import LLMClient
from harness.executor import ToolBackend, ToolExecutionHarness
from harness.hitl import HitlGate
from harness.loop import AgentLoop
from plugins.registry import PluginRegistry


class StateStoreAudit:
    """Appends verification verdicts to the hash-chained audit log via ``mcp-state-store``."""

    def __init__(self, backend: ToolBackend) -> None:
        self._backend = backend

    async def record(self, tenant_id: str, event: dict[str, Any]) -> None:
        from state.canonical import canonical_bytes, sha256_hex

        digest = sha256_hex(canonical_bytes(event))  # digest only: no raw content in the log
        await self._backend.call(
            "audit_append",
            {"tenant_id": tenant_id, "event_type": "verify.verdict", "payload_digest": digest},
            0.5,
        )


def build_service(
    *,
    registry: PluginRegistry,
    backend: ToolBackend,
    llm: LLMClient,
    verifier: VerificationSubagent,
    hitl: HitlGate | None = None,
    model: str | None = None,
) -> AgentService:
    harness = ToolExecutionHarness(backend, registry, hitl=hitl)
    loop = AgentLoop(harness, RetrievalReasoner(llm, model), verifier)
    graph = build_graph(TriageClassifier(), loop, ExecutionSubagent(harness), ROLE)
    return AgentService(graph, registry)


def build_verifier(
    models_dir: Path, relevance: Relevance | None = None, audit: Any = None, strict: bool = False
) -> VerificationSubagent:
    """Real local models. Any load failure leaves the verifier model-less, i.e. fail-closed
    (every draft is vetoed and the assistant abstains)."""
    from agent.nli import OnnxNli

    try:
        nli = OnnxNli(models_dir)
    except Exception:
        nli = None
    if relevance is None:
        try:
            from retrieval.models_onnx import OnnxBiEncoder

            relevance = BiEncoderRelevance(OnnxBiEncoder(models_dir, "fp16"))
        except Exception:
            relevance = None
    return VerificationSubagent(nli, relevance, audit=audit, strict=strict)


async def start(
    settings: Any, registry: PluginRegistry, llm: LLMClient
) -> tuple[AgentService, Any]:
    """Connect to the MCP servers from ``mcp_config.json`` and build the service."""
    from agent.mcp_client import McpHost
    from contracts.mcp_config import load_mcp_config

    host = await McpHost.from_config(load_mcp_config(settings.mcp_config_path))
    verifier = await asyncio.to_thread(
        build_verifier, settings.models_dir, None, StateStoreAudit(host)
    )
    return build_service(
        registry=registry, backend=host, llm=llm, verifier=verifier, model=settings.openrouter_model
    ), host
