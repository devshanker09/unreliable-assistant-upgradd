"""LangGraph runtime (design.md C5, `[R]`): triage -> route -> subagent loop -> response.

The graph is thin on purpose: it routes on the triage result and delegates the bounded loop (state
machine, limits, breaker, HITL) to ``harness.loop.AgentLoop``. Nothing in this graph can call an
MCP server; tool calls only happen inside the loop, through the harness.
"""

from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from agent.execution import REJECTION_TEXT, ExecutionSubagent
from agent.triage import TriageClassifier, TriageResult
from harness.loop import ABSTENTION_TEMPLATE, AgentLoop, LoopResult
from observability.tracing import span

CAPABILITY_TEXT = (
    "I answer questions about tenant provisioning steps, subscription tiers and standard "
    "maintenance windows from the internal documentation. Which tenant and topic do you need?"
)
OOS_TEXT = (
    "That question is outside what this assistant covers: tenant provisioning steps, subscription "
    "tiers and standard maintenance windows. Please contact the owning team."
)
__all__ = ["CAPABILITY_TEXT", "OOS_TEXT", "ABSTENTION_TEMPLATE", "REJECTION_TEXT", "build_graph"]


class GraphState(TypedDict, total=False):
    tenant_id: str
    user_id: str
    role: str
    trace_id: str
    query: str
    triage: TriageResult
    result: LoopResult | None
    status: str
    answer: str | None


def build_graph(
    triage: TriageClassifier, loop: AgentLoop, execution: ExecutionSubagent, role: str
) -> Any:
    async def triage_node(state: GraphState) -> GraphState:
        with span("triage.classify"):
            result = triage.classify(state["query"])
        return {"triage": result}

    def route(state: GraphState) -> str:
        return state["triage"].route

    async def direct(state: GraphState) -> GraphState:
        return {"status": "ANSWERED", "answer": CAPABILITY_TEXT, "result": None}

    async def oos(state: GraphState) -> GraphState:
        return {"status": "REJECTED", "answer": OOS_TEXT, "result": None}

    async def rag(state: GraphState) -> GraphState:
        res = await loop.run(
            tenant_id=state["tenant_id"],
            user_id=state["user_id"],
            role=role,
            trace_id=state["trace_id"],
            query=state["query"],
        )
        return {"result": res, "status": res.status, "answer": res.answer}

    async def transaction(state: GraphState) -> GraphState:
        if await execution.handle(state["query"]) is None:
            return {"status": "REJECTED", "answer": REJECTION_TEXT, "result": None}
        # A planner is plugged in: the Tier 3 call would be submitted here through the harness and
        # freeze as PENDING_APPROVAL. No planner ships in this release.
        return {"status": "REJECTED", "answer": REJECTION_TEXT, "result": None}  # pragma: no cover

    g = StateGraph(GraphState)
    g.add_node("triage", triage_node)
    g.add_node("direct", direct)
    g.add_node("oos", oos)
    g.add_node("rag", rag)
    g.add_node("transaction", transaction)
    g.set_entry_point("triage")
    g.add_conditional_edges(
        "triage",
        route,
        {
            "DIRECT_ANSWER": "direct",
            "REJECT_OOS": "oos",
            "HYBRID_RAG": "rag",
            "TRANSACTION_EXEC": "transaction",
        },
    )
    for n in ("direct", "oos", "rag", "transaction"):
        g.add_edge(n, END)
    return g.compile()
