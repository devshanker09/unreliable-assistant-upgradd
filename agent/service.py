"""Request orchestration: pre-hooks -> LangGraph -> ``AgentQueryOut`` (design.md §6.8, §8).

The PRE_EXECUTION guardrails (PII redaction, then injection shield) run first and fail closed: a
rejected request raises the §6.7 error and nothing downstream sees its text. The tenant on the
response is the tenant that was authenticated for the request, never one taken from retrieved text.
After the answer is built, POST_EXECUTION plugins (RAGAS auditor) run in the background: they never
block or change the response.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any
from uuid import uuid4

from contracts.tools import AgentQueryIn, AgentQueryOut
from observability import metrics
from observability.tracing import current_trace_id, span
from plugins.base import HookContext
from plugins.ragas_auditor import PostExecResult
from plugins.registry import PluginRegistry

log = logging.getLogger("agent.service")
ROLE = "retrieval_subagent"  # tool grants of the Retrieval Subagent: Tier 1/2 only (Gate 7)


def _traceparent(trace_id: str | None) -> str | None:
    if trace_id and len(trace_id) == 32:
        return f"00-{trace_id}-0000000000000001-01"
    return None


class AgentService:
    def __init__(self, graph: Any, registry: PluginRegistry) -> None:
        self._graph = graph
        self._registry = registry
        self._background: set[asyncio.Task[None]] = set()

    def _post(self, result: PostExecResult) -> None:
        async def run() -> None:
            await asyncio.to_thread(self._registry.run_hook, "POST_EXECUTION", result)

        task = asyncio.get_running_loop().create_task(run())
        self._background.add(task)  # keep a reference until it finishes
        task.add_done_callback(self._background.discard)

    async def handle(self, body: AgentQueryIn, trace_id: str | None = None) -> AgentQueryOut:
        started = time.perf_counter()
        request_id = uuid4()
        with span("agent.request", traceparent=_traceparent(trace_id), tenant=body.tenant_id):
            trace_id = current_trace_id() or trace_id or secrets.token_hex(16)
            with span("hook.pre"):
                outcome = self._registry.run_pre_execution(
                    HookContext(str(request_id), body.tenant_id, body.user_id, body.query)
                )
            outcome.raise_for_rejection()  # E_INJECTION / E_PII_FAIL; the text is already dropped
            state = await self._graph.ainvoke(
                {
                    "tenant_id": body.tenant_id,
                    "user_id": body.user_id,
                    "role": ROLE,
                    "trace_id": trace_id,
                    "query": outcome.text,
                }
            )
        res = state.get("result")
        status = state["status"]
        out = AgentQueryOut(
            tenant_id=body.tenant_id,
            request_id=request_id,
            trace_id=trace_id,
            status=status,
            answer=state.get("answer"),
            citations=list(res.citations) if res else [],
            # nli_support_ratio for verified answers; a fixed capability message has no claims to
            # verify, so it reports 1.0 to satisfy the §6.8 contract for ANSWERED (README, M7).
            faithfulness=(res.faithfulness if res else (1.0 if status == "ANSWERED" else None)),
        )
        metrics.request_done(status, (time.perf_counter() - started) * 1000)
        if res is not None and status == "ANSWERED":
            self._post(
                PostExecResult(
                    str(request_id),
                    body.tenant_id,
                    status,
                    outcome.text,
                    out.answer,
                    tuple(res.contexts),
                )  # fmt: skip
            )
        return out
