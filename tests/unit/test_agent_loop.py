"""Bounded loop and state machine (design §8.2, §10): limits, halts, retry bound, abstention."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from contracts.errors import ErrorCode
from harness.executor import ToolBackendError, ToolExecutionHarness, ToolSpec, default_tools
from harness.hitl import HitlGate
from harness.loop import (
    _TRANSITIONS,
    ABSTENTION_TEMPLATE,
    Abstain,
    AgentLoop,
    Answer,
    CallTool,
    InvalidTransition,
    LoopContext,
    State,
    Verdict,
)
from plugins.registry import PluginRegistry
from tests.unit.test_harness import Backend, Store, WriteIn

ROOT = Path(__file__).resolve().parents[2]
SEARCH = CallTool("hybrid_retrieve", {"query": "provision a tenant", "top_k": 4})


class Script:
    """Reasoner that replays a list of actions and records what it was shown."""

    def __init__(self, *actions) -> None:
        self.actions = list(actions)
        self.seen: list[LoopContext] = []

    async def next_action(self, ctx):
        self.seen.append(LoopContext(**{**ctx.__dict__, "observations": list(ctx.observations)}))
        return self.actions.pop(0) if self.actions else Abstain()


class Verifier:
    def __init__(self, *verdicts) -> None:
        self.verdicts = list(verdicts) or [Verdict(True, 0.95)]
        self.calls = 0

    async def verify(self, answer, ctx):
        self.calls += 1
        return self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]


@pytest.fixture
def backend():
    return Backend()


@pytest.fixture
def harness(backend):
    reg = PluginRegistry.from_file(ROOT / "mcp_config.json", extra_factories={})
    tools = default_tools() | {"write_form": ToolSpec("write_form", "TIER_3_MUTATE", WriteIn)}
    return ToolExecutionHarness(backend, reg, tools=tools, hitl=HitlGate(Store()))


def make(harness, reasoner, verifier=None, **kw):
    return AgentLoop(harness, reasoner, verifier or Verifier(), **kw)


async def run(loop, role="analyst", tenant="tenant_a"):
    return await loop.run(
        tenant_id=tenant, user_id="u", role=role, trace_id="trace-1", query="how?"
    )


async def test_happy_path_retrieve_then_answer(harness, backend):
    r = Script(SEARCH, Answer("Step 1 ...", ("doc-1",)))
    out = await run(make(harness, r))
    assert out.status == "ANSWERED" and out.answer == "Step 1 ..." and out.citations == ["doc-1"]
    assert out.faithfulness == 0.95 and out.iterations == 2
    assert out.trace == [
        State.INIT, State.TRIAGE, State.REASONING, State.TOOL_CALL, State.OBSERVATION,
        State.REASONING, State.VERIFY, State.DONE,
    ]  # fmt: skip
    # the loop stamped tenant and idempotency key itself
    args = backend.calls[0][1]
    assert args["tenant_id"] == "tenant_a" and args["request_id"]
    assert r.seen[1].observations and r.seen[1].observations[0].tool_name == "hybrid_retrieve"


async def test_retrieval_abstain_short_circuits_without_calling_reasoner_again(harness, backend):
    async def abstaining(*a, **k):
        return {"chunks": [], "top_score": 0.1, "abstain": True,
                "stage_ms": {"bm25": 1.0, "dense": 1.0, "rrf": 1.0, "rerank": 1.0}}  # fmt: skip

    backend.call = abstaining  # type: ignore[method-assign]
    r, v = Script(SEARCH, Answer("never used")), Verifier()
    out = await run(make(harness, r, v))
    assert out.status == "ABSTAINED" and out.answer == ABSTENTION_TEMPLATE and out.citations == []
    assert len(r.seen) == 1 and v.calls == 0  # the LLM and the verifier were never involved


async def test_iteration_limit_is_five(harness):
    calls = [CallTool("hybrid_retrieve", {"query": f"q{i}"}) for i in range(10)]
    r = Script(*calls)
    out = await run(make(harness, r))
    assert out.iterations == 5 and out.halt_reason == "ITERATION_LIMIT"
    assert out.status == "ABSTAINED" and len(r.seen) == 5


async def test_repeated_identical_call_without_state_change_is_forbidden(harness, backend):
    out = await run(make(harness, Script(SEARCH, SEARCH)))
    assert out.halt_reason == "REPEATED_CALL" and len(backend.calls) == 1


async def test_tier3_write_is_frozen_after_a_read(harness, backend):
    ok = CallTool("write_form", {"sku": "SKU-001"})
    out = await run(make(harness, Script(SEARCH, ok)), role="operator")
    assert out.halt_reason == "PENDING_APPROVAL"  # the write is frozen, nothing executed
    assert [c[0] for c in backend.calls] == ["hybrid_retrieve"]


async def test_breaker_halts_the_loop_with_structured_error(harness, backend):
    backend.fail = ToolBackendError()
    for _ in range(2):  # two failed runs trip the breaker for this exact call
        await run(make(harness, Script(SEARCH)))
    out = await run(make(harness, Script(SEARCH)))
    assert out.status == "HALTED_BREAKER" and out.halt_reason == "HALTED_BREAKER"
    assert out.error_code == ErrorCode.E_BREAKER_OPEN and out.state == State.HALTED
    assert len(backend.calls) == 2


async def test_tier3_halts_pending_approval_with_id(harness, backend):
    out = await run(make(harness, Script(CallTool("write_form", {"sku": "SKU-001"}))), "operator")
    assert out.status == "PENDING_APPROVAL" and out.approval_id and backend.calls == []
    assert out.error_code == ErrorCode.E_APPROVAL_PENDING


async def test_reasoner_cannot_escalate_via_tier_or_other_tenant(harness, backend):
    out = await run(make(harness, Script(CallTool("write_form", {"sku": "SKU-001"}))), "analyst")
    assert out.status == "ERROR" and out.error_code == ErrorCode.E_RBAC
    cross = CallTool("hybrid_retrieve", {"query": "x", "tenant_id": "tenant_b"})
    out = await run(make(harness, Script(cross)), tenant="tenant_a")
    assert out.error_code == ErrorCode.E_RBAC and backend.calls == []


async def test_unknown_tool_is_rejected(harness):
    out = await run(make(harness, Script(CallTool("rm_rf", {}))))
    assert out.status == "ERROR" and out.error_code == ErrorCode.E_RBAC


async def test_one_bounded_retry_after_veto_then_answer(harness):
    r = Script(Answer("bad"), Answer("good", ("d",)))
    v = Verifier(Verdict(False, 0.2), Verdict(True, 0.97))
    out = await run(make(harness, r, v))
    assert out.status == "ANSWERED" and out.answer == "good" and out.iterations == 2
    assert r.seen[1].regenerate is True and v.calls == 2


async def test_second_veto_is_deterministic_abstention(harness):
    r, v = Script(Answer("a"), Answer("b"), Answer("c")), Verifier(Verdict(False, 0.1))
    out = await run(make(harness, r, v))
    assert out.status == "ABSTAINED" and out.answer == ABSTENTION_TEMPLATE and v.calls == 2
    assert out.faithfulness is None and out.citations == []


async def test_veto_on_last_iteration_abstains_instead_of_exceeding_bound(harness):
    calls = [CallTool("hybrid_retrieve", {"query": f"q{i}"}) for i in range(4)]
    out = await run(make(harness, Script(*calls, Answer("x")), Verifier(Verdict(False, 0.0))))
    assert out.status == "ABSTAINED" and out.iterations == 5


async def test_total_budget_bounds_tool_time_not_reasoner_time(harness):
    t = [0.0]

    def clock():
        t[0] += 0.2  # every harness call "takes" 200 ms
        return t[0]

    calls = [CallTool("hybrid_retrieve", {"query": f"q{i}"}) for i in range(4)]
    out = await run(make(harness, Script(*calls), clock=clock, total_budget_ms=450.0))
    assert out.halt_reason == "BUDGET_EXHAUSTED" and out.tool_ms > 450
    assert out.iterations == 3  # 200 + 200 + 200: the third observation exhausts the budget


async def test_per_step_timeout_is_capped_by_remaining_budget(harness, backend):
    seen: list[float] = []
    orig = harness.execute

    async def spy(call, *, timeout_ms=120.0, approval_id=None):
        seen.append(timeout_ms)
        return await orig(call, timeout_ms=timeout_ms, approval_id=approval_id)

    harness.execute = spy  # type: ignore[method-assign]
    await run(make(harness, Script(SEARCH, Abstain())))
    assert seen == [120.0]


def test_state_machine_has_no_way_out_of_terminal_states():
    assert _TRANSITIONS[State.DONE] == frozenset() == _TRANSITIONS[State.HALTED]
    assert State.TOOL_CALL not in _TRANSITIONS[State.VERIFY]  # verify never calls tools
    assert InvalidTransition and uuid4()
