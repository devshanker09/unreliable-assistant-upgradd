"""Bounded agent loop and state machine (design.md §8.2, §10, Blueprint Gate 4 / Gate 9).

``INIT -> TRIAGE -> REASONING -> TOOL_CALL -> OBSERVATION -> VERIFY -> DONE | HALTED``.

Limits [M G4]: max_iterations 5, per_step_timeout 120 ms, total_loop_budget 450 ms;
a repeated identical tool call with no state mutation in between is forbidden. The time budgets
bound orchestration and tool calls only; reasoner (LLM) time is excluded and tracked
separately (design §8.2, A-20). Halt reasons: ``HALTED_BREAKER`` and ``PENDING_APPROVAL`` (design),
plus ``ITERATION_LIMIT``, ``BUDGET_EXHAUSTED`` and ``REPEATED_CALL`` for the bounds above.

Verification veto (design §8.2 [R]): at most one regeneration, counted as an iteration; a second
veto is a deterministic abstention. A retrieval result with ``abstain = true`` short-circuits to the
abstention template without calling the reasoner again (Gate 9.3).

The loop owns the idempotency key and the tenant: it stamps both on every call from its own
context. A reasoner-supplied ``tenant_id`` that differs is left alone, so the harness rejects it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol
from uuid import uuid4

from api.errors import AppError
from contracts.errors import ErrorCode
from contracts.tools import AgentStatus, ToolCall
from harness.executor import PER_STEP_TIMEOUT_MS, ToolExecutionHarness, args_hash_of
from harness.rbac import T3
from observability.tracing import span

MAX_ITERATIONS = 5
TOTAL_LOOP_BUDGET_MS = 450.0
ABSTENTION_TEMPLATE = (
    "The documentation does not cover this question. "
    "Please contact the owning team for an authoritative answer."
)
BREAKER_REMEDIATION = (
    "Tool calls were halted after repeated failures of the same call. "
    "Do not retry; contact the owning team."
)


class State(StrEnum):
    INIT = "INIT"
    TRIAGE = "TRIAGE"
    REASONING = "REASONING"
    TOOL_CALL = "TOOL_CALL"
    OBSERVATION = "OBSERVATION"
    VERIFY = "VERIFY"
    DONE = "DONE"
    HALTED = "HALTED"


_TRANSITIONS: dict[State, frozenset[State]] = {
    State.INIT: frozenset({State.TRIAGE, State.HALTED}),
    State.TRIAGE: frozenset({State.REASONING, State.DONE, State.HALTED}),
    State.REASONING: frozenset({State.TOOL_CALL, State.VERIFY, State.DONE, State.HALTED}),
    State.TOOL_CALL: frozenset({State.OBSERVATION, State.DONE, State.HALTED}),
    State.OBSERVATION: frozenset({State.REASONING, State.HALTED}),
    State.VERIFY: frozenset({State.DONE, State.REASONING, State.HALTED}),
    State.DONE: frozenset(),
    State.HALTED: frozenset(),
}

HaltReason = Literal[
    "HALTED_BREAKER",
    "PENDING_APPROVAL",
    "ITERATION_LIMIT",
    "BUDGET_EXHAUSTED",
    "REPEATED_CALL",
    "TOOL_ERROR",
]


@dataclass(frozen=True)
class CallTool:
    tool_name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Answer:
    text: str
    citations: tuple[str, ...] = ()


@dataclass(frozen=True)
class Abstain:
    pass


Action = CallTool | Answer | Abstain


@dataclass
class Observation:
    tool_name: str
    output: dict[str, Any]


@dataclass
class LoopContext:
    """What the reasoner sees. Observations are raw here; compression is the memory layer's job."""

    tenant_id: str
    query: str
    observations: list[Observation] = field(default_factory=list)
    iteration: int = 0
    regenerate: bool = False  # True after a verification veto


@dataclass(frozen=True)
class Verdict:
    ok: bool
    support_ratio: float | None = None


class Reasoner(Protocol):
    async def next_action(self, ctx: LoopContext) -> Action: ...


class Verifier(Protocol):
    async def verify(self, answer: Answer, ctx: LoopContext) -> Verdict: ...


@dataclass
class LoopResult:
    status: AgentStatus
    state: State
    halt_reason: HaltReason | None = None
    answer: str | None = None
    citations: list[str] = field(default_factory=list)
    faithfulness: float | None = None
    approval_id: str | None = None
    error_code: ErrorCode | None = None
    iterations: int = 0
    tool_ms: float = 0.0  # time spent in harness/tool calls (what the budget bounds)
    trace: list[State] = field(default_factory=list)
    contexts: list[str] = field(default_factory=list)  # retrieved chunk texts, for post-hoc audit


class InvalidTransition(RuntimeError):  # noqa: N818 - a programming error, not a domain signal
    pass


class AgentLoop:
    def __init__(
        self,
        harness: ToolExecutionHarness,
        reasoner: Reasoner,
        verifier: Verifier,
        *,
        max_iterations: int = MAX_ITERATIONS,
        per_step_timeout_ms: float = PER_STEP_TIMEOUT_MS,
        total_budget_ms: float = TOTAL_LOOP_BUDGET_MS,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._harness = harness
        self._reasoner = reasoner
        self._verifier = verifier  # mandatory: an answer is never released unverified
        self._max_iter = max_iterations
        self._step_ms = per_step_timeout_ms
        self._budget_ms = total_budget_ms
        self._clock = clock

    async def run(
        self, *, tenant_id: str, user_id: str, role: str, trace_id: str, query: str
    ) -> LoopResult:
        res = LoopResult(status="ERROR", state=State.INIT, trace=[State.INIT])
        ctx = LoopContext(tenant_id=tenant_id, query=query)
        seen: set[tuple[str, str]] = set()  # calls made since the last state mutation
        retried = False

        def go(new: State) -> None:
            if new not in _TRANSITIONS[res.state]:
                raise InvalidTransition(f"{res.state} -> {new}")
            res.state = new
            res.trace.append(new)

        def halt(
            reason: HaltReason, status: AgentStatus, code: ErrorCode | None = None
        ) -> LoopResult:
            go(State.HALTED)
            res.halt_reason, res.status, res.error_code = reason, status, code
            return res

        def abstain() -> LoopResult:
            go(State.DONE)
            res.status, res.answer, res.citations, res.faithfulness = (
                "ABSTAINED",
                ABSTENTION_TEMPLATE,
                [],
                None,
            )
            return res

        go(State.TRIAGE)  # M7 replaces this pass-through with the real classifier
        go(State.REASONING)
        while True:
            if res.iterations >= self._max_iter:
                return halt("ITERATION_LIMIT", "ABSTAINED")
            res.iterations += 1
            ctx.iteration = res.iterations
            with span("agent.react.step", phase="reason", iteration=res.iterations):
                action = await self._reasoner.next_action(ctx)

            if isinstance(action, Abstain):
                return abstain()

            if isinstance(action, Answer):
                go(State.VERIFY)
                verdict = await self._verifier.verify(action, ctx)
                if verdict.ok:
                    go(State.DONE)
                    res.status, res.answer = "ANSWERED", action.text
                    res.citations, res.faithfulness = list(action.citations), verdict.support_ratio
                    return res
                if retried or res.iterations >= self._max_iter:
                    go(State.DONE)  # second veto, or no iteration left to regenerate in
                    return abstain_from_verify(res)
                retried, ctx.regenerate = True, True
                go(State.REASONING)
                continue

            # --- tool call ---------------------------------------------------------------
            go(State.TOOL_CALL)
            ctx.regenerate = False
            tier = self._harness.tier_of(action.tool_name)
            args = dict(action.args)
            args.setdefault("tenant_id", tenant_id)
            key = uuid4()
            if tier is None:
                return halt("TOOL_ERROR", "ERROR", ErrorCode.E_RBAC)
            if "request_id" in _request_id_tools(self._harness, action.tool_name):
                args.setdefault("request_id", str(key))
            signature = (action.tool_name, args_hash_of(args))
            if signature in seen:  # same call, nothing mutated since: forbidden (Gate 4)
                return halt("REPEATED_CALL", "ABSTAINED")
            seen.add(signature)
            remaining = self._budget_ms - res.tool_ms
            if remaining <= 0:
                return halt("BUDGET_EXHAUSTED", "ABSTAINED")
            timeout = min(self._step_ms, remaining)
            call = ToolCall(
                tool_name=action.tool_name,
                args=args,
                tier=tier,
                idempotency_key=key,
                tenant_id=tenant_id,
                user_id=user_id,
                role=role,
                trace_id=trace_id,
            )
            t0 = self._clock()
            try:
                with span(
                    "agent.react.step", phase="act", iteration=res.iterations, tool=action.tool_name
                ):
                    result = await self._harness.execute(call, timeout_ms=timeout)
            except AppError as err:
                res.tool_ms += (self._clock() - t0) * 1000
                if err.code == ErrorCode.E_BREAKER_OPEN:
                    return halt("HALTED_BREAKER", "HALTED_BREAKER", err.code)
                if err.code == ErrorCode.E_MCP_TIMEOUT and res.tool_ms >= self._budget_ms:
                    return halt("BUDGET_EXHAUSTED", "ABSTAINED", err.code)
                return halt("TOOL_ERROR", "ERROR", err.code)
            res.tool_ms += (self._clock() - t0) * 1000

            if result.status == "PENDING_APPROVAL":  # execution frozen until a human decides
                res = _pending(res, result.approval)
                go(State.HALTED)
                return res
            if tier == T3:
                seen.clear()  # a mutation happened: earlier calls may legitimately repeat
            output = result.output or {}
            if output.get("abstain") is True:  # deterministic abstention, skip the LLM (Gate 9.3)
                return abstain()
            go(State.OBSERVATION)
            ctx.observations.append(Observation(action.tool_name, output))
            res.contexts += [str(c.get("text", "")) for c in output.get("chunks", [])]
            if res.tool_ms >= self._budget_ms:
                return halt("BUDGET_EXHAUSTED", "ABSTAINED")
            go(State.REASONING)


def abstain_from_verify(res: LoopResult) -> LoopResult:
    res.status, res.answer, res.citations, res.faithfulness = (
        "ABSTAINED",
        ABSTENTION_TEMPLATE,
        [],
        None,
    )
    return res


def _pending(res: LoopResult, approval: Any) -> LoopResult:
    res.status, res.halt_reason, res.error_code = (
        "PENDING_APPROVAL",
        "PENDING_APPROVAL",
        ErrorCode.E_APPROVAL_PENDING,
    )
    res.approval_id = str(approval.approval_id) if approval is not None else None
    return res


def _request_id_tools(harness: ToolExecutionHarness, tool_name: str) -> set[str]:
    return harness.input_fields(tool_name)
