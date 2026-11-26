"""Execution Subagent (design.md §7): validation, form submission, workflow transitions.

Bound only to ``mcp-state-store``; no RAG, no web; Tier 3 goes through the harness HITL freeze.
No transactional tool is registered in this release and there is no natural-language planner, so
without an injected ``TransactionPlanner`` every transactional request is rejected. That is the
honest state of the product: the assistant answers questions from documentation (CLAUDE.md).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from harness.executor import ToolExecutionHarness
from harness.loop import CallTool

REJECTION_TEXT = (
    "This assistant answers questions from the documentation and cannot carry out changes. "
    "Please use the owning team's change process."
)


class TransactionPlanner(Protocol):
    async def plan(self, query: str) -> CallTool | None: ...


@dataclass
class ExecutionSubagent:
    harness: ToolExecutionHarness
    planner: TransactionPlanner | None = None

    async def handle(self, query: str) -> CallTool | None:
        """The Tier 3 call to run (it will be frozen for approval), or None -> rejected."""
        if self.planner is None:
            return None
        call = await self.planner.plan(query)
        if call is None or self.harness.tier_of(call.tool_name) != "TIER_3_MUTATE":
            return None
        return call
