"""Tab 1: contract checklist, triage console, scripted state-machine demo, DEMO approval queue.

Everything here is offline: fakes only, no network, no database.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from agent.triage import TriageClassifier
from contracts.base import StrictModel
from contracts.tools import ApprovalRecord
from harness.executor import ToolBackendError, ToolExecutionHarness, ToolSpec, default_tools
from harness.hitl import HitlGate
from harness.loop import Abstain, AgentLoop, Answer, CallTool, LoopResult, Verdict
from plugins.registry import PluginRegistry
from workbench.common import MCP_CONFIG, ROOT

# (component, path relative to the repo root, design reference). Present/absent comes from the
# filesystem only: "present" means the path exists, not that it works.
COMPONENTS: tuple[tuple[str, str, str], ...] = (
    ("API (FastAPI)", "api", "section 3"),
    ("Contracts", "contracts", "section 6"),
    ("Plugin registry + guardrails", "plugins", "section 11"),
    ("State store / audit", "state", "section 9, 18"),
    ("Hybrid RAG retrieval", "retrieval", "section 5"),
    ("Tool execution harness + loop", "harness", "section 8"),
    ("Triage + agent", "agent", "section 7"),
    ("Memory (goal anchor, compression)", "memory", "section 9"),
    ("Obsidian vault + Graphify", "vault", "section 19"),
    ("MCP servers", "mcp_servers", "section 6.1"),
    ("Evaluation (golden, red team, KPIs)", "eval", "section 14, 15"),
    ("Load tests", "load_tests", "section 21"),
    ("Workflow diagram", "docs/workflow_orchestration.png", "Gate 2"),
    ("MCP / plugin config", "mcp_config.json", "section 11"),
    ("Model lock file", "models.lock.json", "section 5"),
    ("Per-tenant corpus (synthetic)", "corpus", "section 16"),
    ("Streamlit entry point", "app.py", "section 22"),
    ("Observability config", "observability", "section 12"),
    ("Docker Compose", "docker-compose.yml", "section 3"),
)


def contract_checklist(root: Path = ROOT) -> list[dict[str, str]]:
    return [
        {
            "component": name,
            "path": rel,
            "design": ref,
            "status": "present" if (root / rel).exists() else "absent",
        }
        for name, rel, ref in COMPONENTS
    ]


_TRIAGE = TriageClassifier()


def triage(query: str) -> dict[str, Any]:
    """Classify a query with the real local classifier. The query is not stored or logged."""
    r = _TRIAGE.classify(query)
    out = asdict(r)
    out["elapsed_ms"] = round(r.elapsed_ms, 3)
    out["in_scope"] = r.route != "REJECT_OOS"
    return out


# ---------------------------------------------------------------- DEMO fakes
class DemoApprovalStore:
    """In-memory ApprovalStore fake (DEMO). The real store is state.approvals on PostgreSQL."""

    LABEL = "DEMO: in-memory approval store; nothing is written to PostgreSQL"

    def __init__(self) -> None:
        self.records: dict[UUID, ApprovalRecord] = {}

    async def create(self, tenant_id: str, tool_name: str, args_hash: str) -> ApprovalRecord:
        rec = ApprovalRecord.model_construct(
            approval_id=uuid4(), tenant_id=tenant_id, tool_name=tool_name, args_hash=args_hash,
            status="PENDING_APPROVAL", requested_at=datetime.now(UTC), decided_by=None,
            decided_at=None,
        )  # fmt: skip
        self.records[rec.approval_id] = rec
        return rec

    async def get(self, tenant_id: str, approval_id: UUID) -> ApprovalRecord | None:
        rec = self.records.get(approval_id)
        return rec if rec and rec.tenant_id == tenant_id else None

    async def expire(self, tenant_id: str, approval_id: UUID) -> ApprovalRecord | None:
        return self.decide(tenant_id, approval_id, "EXPIRED", "system")

    def decide(self, tenant_id: str, approval_id: UUID, status: str, by: str):
        rec = self.records.get(approval_id)
        if rec is None or rec.tenant_id != tenant_id or rec.status != "PENDING_APPROVAL":
            return None  # unknown, other tenant's, or already decided
        rec.status, rec.decided_by, rec.decided_at = status, by, datetime.now(UTC)
        return rec

    def rows(self, tenant_id: str) -> list[dict[str, str]]:
        """Only the given tenant's records (tenant isolation)."""
        return [
            {
                "approval_id": str(r.approval_id), "tool": r.tool_name, "status": r.status,
                "args_hash": r.args_hash[:12] + "...", "decided_by": r.decided_by or "",
            }
            for r in self.records.values()
            if r.tenant_id == tenant_id
        ]  # fmt: skip


class DemoWriteIn(StrictModel):
    tenant_id: str
    sku: str


class FakeBackend:
    """Stands in for the MCP host client: canned retrieval output, optional failure."""

    def __init__(self, fail: bool = False, abstain: bool = False) -> None:
        self.fail, self.abstain, self.calls = fail, abstain, 0

    async def call(self, tool_name: str, args: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        self.calls += 1
        if self.fail:
            raise ToolBackendError("E_INTERNAL")
        return {
            "chunks": [], "top_score": 0.1 if self.abstain else 0.9, "abstain": self.abstain,
            "stage_ms": {"bm25": 1.0, "dense": 1.0, "rrf": 1.0, "rerank": 1.0},
        }  # fmt: skip


class ScriptedReasoner:
    def __init__(self, *actions: Any) -> None:
        self.actions = list(actions)

    async def next_action(self, ctx: Any) -> Any:
        return self.actions.pop(0) if self.actions else Abstain()


class AlwaysOkVerifier:
    async def verify(self, answer: Any, ctx: Any) -> Verdict:
        return Verdict(True, None)


def make_demo_harness(
    backend: FakeBackend, store: DemoApprovalStore | None = None
) -> ToolExecutionHarness:
    registry = PluginRegistry.from_file(MCP_CONFIG, extra_factories={})
    tools = default_tools() | {"write_form": ToolSpec("write_form", "TIER_3_MUTATE", DemoWriteIn)}
    hitl = HitlGate(store or DemoApprovalStore())
    return ToolExecutionHarness(backend, registry, tools=tools, hitl=hitl)


SEARCH = CallTool("hybrid_retrieve", {"query": "demo query", "top_k": 4})
SCENARIOS = {
    "answer": "retrieve, then a verified answer",
    "abstain": "retrieval abstains, deterministic abstention",
    "tier3_pending": "Tier 3 write is frozen as PENDING_APPROVAL",
    "tool_failure": "tool fails (one failure; see tab 5 for the breaker)",
}


def run_demo_loop(
    scenario: str, tenant_id: str, store: DemoApprovalStore | None = None
) -> dict[str, Any]:
    """Run the real AgentLoop and harness with fakes. Returns the state-machine trace."""
    if scenario not in SCENARIOS:
        raise ValueError("unknown scenario")
    backend = FakeBackend(fail=scenario == "tool_failure", abstain=scenario == "abstain")
    store = store if store is not None else DemoApprovalStore()
    harness = make_demo_harness(backend, store)
    actions: list[Any] = {
        "answer": [SEARCH, Answer("Demo answer (fake).", ("demo-doc#section",))],
        "abstain": [SEARCH],
        "tier3_pending": [CallTool("write_form", {"sku": "SKU-001"})],
        "tool_failure": [SEARCH],
    }[scenario]
    loop = AgentLoop(harness, ScriptedReasoner(*actions), AlwaysOkVerifier())
    result = asyncio.run(
        loop.run(
            tenant_id=tenant_id, user_id="workbench", role="operator",
            trace_id=f"wb-{uuid4().hex[:8]}", query="demo",
        )
    )  # fmt: skip
    return summarize(result)


def summarize(r: LoopResult) -> dict[str, Any]:
    return {
        "status": r.status,
        "final_state": str(r.state),
        "halt_reason": r.halt_reason,
        "iterations": r.iterations,
        "approval_id": r.approval_id,
        "error_code": r.error_code.value if r.error_code else None,
        "trace": [str(s) for s in r.trace],
    }
