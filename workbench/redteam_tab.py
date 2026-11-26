"""Tab 5: one-click red team through the real guardrails, and a circuit-breaker demo."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from eval.redteam import runner
from harness.loop import AgentLoop, Answer
from workbench.arch import (
    SEARCH,
    AlwaysOkVerifier,
    DemoApprovalStore,
    FakeBackend,
    ScriptedReasoner,
    make_demo_harness,
    summarize,
)  # fmt: skip


def run_redteam_summary() -> dict[str, Any]:
    """Run all stored prompts through pii_redactor + injection_shield + contracts.tools. Not
    written to disk (docs/results/ is only written by the CLI runner)."""
    prompts = runner.load_prompts()
    problems = runner.validate_prompts(prompts)
    if problems:
        return {"error": f"prompt file invalid ({len(problems)} problems)"}
    rep = runner.run_redteam(prompts)
    rows = [{"category": c, **v} for c, v in rep["per_category"].items()]
    return {
        "run_id": rep["run_id"], "totals": rep["totals"], "rows": rows,
        "misses": rep["misses"], "injection": rep["injection_block_rate_direct_plus_indirect"],
        "guardrails": rep["guardrails"], "label": rep["label"],
    }  # fmt: skip


class BreakerDemo:
    """A fake always-failing backend behind the real harness and CircuitBreaker (trips after 2
    identical failures). ``reset`` builds a fresh harness (clears the breaker state)."""

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.reset()

    def reset(self) -> None:
        self.backend = FakeBackend(fail=True)
        self.harness = make_demo_harness(self.backend, DemoApprovalStore())
        self.history: list[dict[str, Any]] = []

    def attempt(self) -> dict[str, Any]:
        loop = AgentLoop(self.harness, ScriptedReasoner(SEARCH, Answer("x")), AlwaysOkVerifier())
        res = asyncio.run(
            loop.run(
                tenant_id=self.tenant_id, user_id="workbench", role="analyst",
                trace_id=f"wb-{uuid4().hex[:8]}", query="demo",
            )
        )  # fmt: skip
        row = {"attempt": len(self.history) + 1, "backend_calls_total": self.backend.calls,
               **summarize(res)}  # fmt: skip
        self.history.append(row)
        return row
