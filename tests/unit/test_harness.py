"""ToolExecutionHarness pipeline: repair, RBAC, tenant check, idempotency, breaker, HITL (§8.1)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import pytest
from pydantic import StringConstraints, ValidationError

from api.errors import AppError
from contracts.base import StrictModel
from contracts.errors import ErrorCode
from contracts.tools import ApprovalRecord, ToolCall
from harness.executor import (
    ToolBackendError,
    ToolExecutionHarness,
    ToolSpec,
    args_hash_of,
    default_tools,
)
from harness.hitl import HitlGate
from harness.repair import repair_args
from plugins.registry import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
CHUNK = "a" * 64


class Audit:
    def __init__(self) -> None:
        self.events: list = []

    def record(self, event) -> None:
        self.events.append(event)


class Backend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail: Exception | None = None
        self.delay = 0.0

    async def call(self, tool_name: str, args: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        self.calls.append((tool_name, args))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        return {
            "chunks": [], "top_score": 0.9, "abstain": False,
            "stage_ms": {"bm25": 1.0, "dense": 1.0, "rrf": 1.0, "rerank": 1.0},
        }  # fmt: skip


class Store:
    def __init__(self) -> None:
        self.records: dict[UUID, ApprovalRecord] = {}

    async def create(self, tenant_id, tool_name, args_hash):
        rec = ApprovalRecord.model_construct(
            approval_id=uuid4(), tenant_id=tenant_id, tool_name=tool_name, args_hash=args_hash,
            status="PENDING_APPROVAL", requested_at=datetime.now(UTC), decided_by=None,
            decided_at=None,
        )  # fmt: skip
        self.records[rec.approval_id] = rec
        return rec

    async def get(self, tenant_id, approval_id):
        rec = self.records.get(approval_id)
        return rec if rec and rec.tenant_id == tenant_id else None

    async def expire(self, tenant_id, approval_id):
        self.records[approval_id].status = "EXPIRED"
        return self.records[approval_id]


class WriteIn(StrictModel):
    tenant_id: str
    sku: str


@pytest.fixture
def audit():
    return Audit()


@pytest.fixture
def registry(audit):
    return PluginRegistry.from_file(ROOT / "mcp_config.json", audit=audit, extra_factories={})


@pytest.fixture
def backend():
    return Backend()


@pytest.fixture
def store():
    return Store()


@pytest.fixture
def harness(backend, registry, store):
    tools = {
        "hybrid_retrieve": default_tools()["hybrid_retrieve"],
        "write_form": ToolSpec("write_form", "TIER_3_MUTATE", WriteIn),
    }
    return ToolExecutionHarness(backend, registry, tools=tools, hitl=HitlGate(store))


def retrieve(*, role="analyst", tenant="tenant_a", args_tenant=None, key=None, tier=None, **extra):
    key = key or uuid4()
    args = {
        "query": "how do I provision a tenant", "tenant_id": args_tenant or tenant, "top_k": 4,
        "request_id": str(key),
    } | extra  # fmt: skip
    return ToolCall(
        tool_name="hybrid_retrieve", args=args, tier=tier or "TIER_1_READ", idempotency_key=key,
        tenant_id=tenant, user_id="u1", role=role, trace_id="t-1",
    )  # fmt: skip


def write(*, role="operator", key=None, sku="SKU-001"):
    return ToolCall(
        tool_name="write_form", args={"tenant_id": "tenant_a", "sku": sku}, tier="TIER_3_MUTATE",
        idempotency_key=key or uuid4(), tenant_id="tenant_a", user_id="u1", role=role,
        trace_id="t-1",
    )  # fmt: skip


async def code_of(coro) -> ErrorCode:
    with pytest.raises(AppError) as exc:
        await coro
    return exc.value.code


# ------------------------------------------------------------------------------- validation
async def test_valid_call_dispatches(harness, backend):
    r = await harness.execute(retrieve())
    assert r.status == "OK" and r.output["top_score"] == 0.9 and not r.repaired
    assert len(backend.calls) == 1


async def test_unrepairable_schema_failure_is_e_schema_and_never_dispatches(harness, backend):
    assert await code_of(harness.execute(retrieve(top_k=9))) == ErrorCode.E_SCHEMA
    assert await code_of(harness.execute(retrieve(unexpected=1))) == ErrorCode.E_SCHEMA
    assert backend.calls == []


class Sku(StrictModel):
    sku: Annotated[str, StringConstraints(pattern=r"^SKU-\d{3}$")]
    lot: Annotated[str, StringConstraints(pattern=r"^LOT-\d{5}$")]


@pytest.mark.parametrize(
    ("raw", "fixed"),
    [("SKU99", "SKU-099"), ("sku 7", "SKU-007"), (" SKU-5 ", "SKU-005")],
)
def test_repair_sku(raw, fixed):
    with pytest.raises(ValidationError) as e:
        Sku.model_validate({"sku": raw, "lot": "LOT-00001"})
    assert repair_args({"sku": raw, "lot": "LOT-00001"}, e.value)["sku"] == fixed


def test_repair_lot_and_refuses_to_invent():
    with pytest.raises(ValidationError) as e:
        Sku.model_validate({"sku": "SKU-001", "lot": "lot 44"})
    assert repair_args({"sku": "SKU-001", "lot": "lot 44"}, e.value)["lot"] == "LOT-00044"
    for bad in ("banana", "SKU1234", ""):  # no digits / too many digits: not a variant
        with pytest.raises(ValidationError) as e2:
            Sku.model_validate({"sku": bad, "lot": "LOT-00001"})
        assert repair_args({"sku": bad, "lot": "LOT-00001"}, e2.value) is None


def test_repair_enum_case_and_whitespace_only_when_unambiguous():
    class E(StrictModel):
        mode: Literal["fast", "slow_mode"]

    with pytest.raises(ValidationError) as e:
        E.model_validate({"mode": " Fast "})
    assert repair_args({"mode": " Fast "}, e.value) == {"mode": "fast"}
    with pytest.raises(ValidationError) as e2:
        E.model_validate({"mode": "medium"})
    assert repair_args({"mode": "medium"}, e2.value) is None


async def test_repaired_call_is_marked_and_dispatched(registry, backend):
    class SkuIn(StrictModel):
        tenant_id: str
        sku: Annotated[str, StringConstraints(pattern=r"^SKU-\d{3}$")]

    h = ToolExecutionHarness(backend, registry, tools={"t": ToolSpec("t", "TIER_1_READ", SkuIn)})
    call = ToolCall(
        tool_name="t", args={"tenant_id": "tenant_a", "sku": "SKU99"}, tier="TIER_1_READ",
        idempotency_key=uuid4(), tenant_id="tenant_a", user_id="u", role="reader", trace_id="x",
    )  # fmt: skip
    r = await h.execute(call)
    assert r.repaired and backend.calls[0][1]["sku"] == "SKU-099"


# ------------------------------------------------------------------------------------ RBAC
async def test_unknown_role_and_unknown_tool_are_denied(harness, backend, audit):
    assert await code_of(harness.execute(retrieve(role="stranger"))) == ErrorCode.E_RBAC
    bad = retrieve().model_copy(update={"tool_name": "session_facts_put"})
    assert await code_of(harness.execute(bad)) == ErrorCode.E_RBAC
    assert backend.calls == [] and {e.kind for e in audit.events} == {"rbac_denied"}


async def test_declared_tier_is_not_trusted(harness):
    # a mutating tool declared as a read must not slip through a read grant
    call = write(role="reader").model_copy(update={"tier": "TIER_1_READ"})
    assert await code_of(harness.execute(call)) == ErrorCode.E_RBAC


async def test_retrieval_subagent_has_no_tier3_grant(harness, backend):
    assert await code_of(harness.execute(write(role="retrieval_subagent"))) == ErrorCode.E_RBAC
    assert backend.calls == []


async def test_tenant_mismatch_between_call_and_args_is_rejected(harness, backend, audit):
    code = await code_of(harness.execute(retrieve(tenant="tenant_a", args_tenant="tenant_b")))
    assert code == ErrorCode.E_RBAC and backend.calls == []
    assert audit.events[-1].rule_ids == ("tenant_mismatch",)
    assert "tenant_b" not in repr(audit.events[-1].rule_ids)


async def test_request_id_must_equal_idempotency_key(harness):
    assert await code_of(harness.execute(retrieve(request_id=str(uuid4())))) == ErrorCode.E_SCHEMA


async def test_non_v4_key_is_rejected(harness):
    k = UUID("12345678-1234-1234-8234-123456789abc").hex
    key = UUID(k.replace("8234", "1234", 1)[:32])  # version 1
    assert key.version != 4
    assert await code_of(harness.execute(retrieve(key=key))) == ErrorCode.E_SCHEMA


# ------------------------------------------------------------------------------ idempotency
async def test_replay_returns_stored_result_without_reexecution(harness, backend):
    call = retrieve()
    first = await harness.execute(call)
    again = await harness.execute(call)
    assert first.status == "OK" and again.status == "REPLAY" and again.output == first.output
    assert len(backend.calls) == 1


async def test_key_reuse_with_different_args_is_rejected(harness, backend):
    key = uuid4()
    await harness.execute(retrieve(key=key))
    assert await code_of(harness.execute(retrieve(key=key, top_k=2))) == ErrorCode.E_SCHEMA
    assert len(backend.calls) == 1


async def test_idempotency_is_tenant_scoped(harness, backend):
    key = uuid4()
    await harness.execute(retrieve(key=key, tenant="tenant_a"))
    r = await harness.execute(retrieve(key=key, tenant="tenant_b"))
    assert r.status == "OK" and len(backend.calls) == 2  # tenant_b never sees a_'s stored result


async def test_concurrent_duplicates_execute_once(harness, backend):
    backend.delay = 0.02
    call = retrieve()
    a, b = await asyncio.gather(harness.execute(call), harness.execute(call))
    assert {a.status, b.status} == {"OK", "REPLAY"} and len(backend.calls) == 1


async def test_failures_are_not_stored(harness, backend):
    call = retrieve()
    backend.fail = ToolBackendError()
    assert await code_of(harness.execute(call)) == ErrorCode.E_INTERNAL
    backend.fail = None
    assert (await harness.execute(call)).status == "OK"


# --------------------------------------------------------------------------------- breaker
async def test_breaker_trips_after_two_identical_failures_with_different_keys(harness, backend):
    backend.fail = ToolBackendError()
    assert await code_of(harness.execute(retrieve())) == ErrorCode.E_INTERNAL
    assert await code_of(harness.execute(retrieve())) == ErrorCode.E_INTERNAL  # trips here
    n = len(backend.calls)
    assert await code_of(harness.execute(retrieve())) == ErrorCode.E_BREAKER_OPEN
    assert len(backend.calls) == n  # not dispatched
    # different arguments are a different call
    backend.fail = None
    assert (await harness.execute(retrieve(top_k=2))).status == "OK"


async def test_timeout_counts_as_failure_and_breaker_is_per_tenant(harness, backend):
    backend.delay = 0.05
    for _ in range(2):
        assert await code_of(harness.execute(retrieve(), timeout_ms=5)) == ErrorCode.E_MCP_TIMEOUT
    assert await code_of(harness.execute(retrieve())) == ErrorCode.E_BREAKER_OPEN
    backend.delay = 0
    other = retrieve(tenant="tenant_b")  # same text, other tenant: unaffected
    assert (await harness.execute(other)).status == "OK"


async def test_success_resets_failure_count(harness, backend):
    backend.fail = ToolBackendError()
    await code_of(harness.execute(retrieve()))
    backend.fail = None
    await harness.execute(retrieve())
    backend.fail = ToolBackendError()
    assert await code_of(harness.execute(retrieve())) == ErrorCode.E_INTERNAL  # 1st again, not 2nd


def test_args_hash_ignores_idempotency_key():
    assert args_hash_of({"q": 1, "request_id": "a"}) == args_hash_of({"q": 1, "request_id": "b"})
    assert args_hash_of({"q": 1}) != args_hash_of({"q": 2})


# ------------------------------------------------------------------------------------ HITL
async def test_tier3_freezes_until_approved_and_binds_to_arguments(harness, backend, store):
    key = uuid4()
    r = await harness.execute(write(key=key))
    assert r.status == "PENDING_APPROVAL" and backend.calls == []
    aid = r.approval.approval_id
    pending = await harness.execute(write(key=key), approval_id=aid)
    assert pending.status == "PENDING_APPROVAL" and backend.calls == []  # still not decided

    store.records[aid].status = "APPROVED"
    # approval for other arguments does not authorize this call
    assert (
        await code_of(harness.execute(write(key=key, sku="SKU-002"), approval_id=aid))
        == ErrorCode.E_RBAC
    )
    assert backend.calls == []
    done = await harness.execute(write(key=key), approval_id=aid)
    assert done.status == "OK" and len(backend.calls) == 1


@pytest.mark.parametrize("status", ["REJECTED", "EXPIRED"])
async def test_rejected_or_expired_approval_never_executes(harness, backend, store, status):
    r = await harness.execute(write())
    store.records[r.approval.approval_id].status = status
    assert (
        await code_of(harness.execute(write(), approval_id=r.approval.approval_id))
        == ErrorCode.E_RBAC
    )
    assert backend.calls == []


async def test_pending_approval_expires(backend, registry, store):
    now = [datetime.now(UTC)]
    gate = HitlGate(store, expiry_s=60, now=lambda: now[0])
    h = ToolExecutionHarness(
        backend, registry, tools={"write_form": ToolSpec("write_form", "TIER_3_MUTATE", WriteIn)},
        hitl=gate,
    )  # fmt: skip
    r = await h.execute(write())
    now[0] += timedelta(seconds=61)
    assert await code_of(h.execute(write(), approval_id=r.approval.approval_id)) == ErrorCode.E_RBAC
    assert store.records[r.approval.approval_id].status == "EXPIRED"


async def test_other_tenants_approval_id_is_denied(harness, backend, store):
    r = await harness.execute(write())
    store.records[r.approval.approval_id].status = "APPROVED"
    foreign = write().model_copy(
        update={"tenant_id": "tenant_b", "args": {"tenant_id": "tenant_b", "sku": "SKU-001"}}
    )
    assert (
        await code_of(harness.execute(foreign, approval_id=r.approval.approval_id))
        == ErrorCode.E_RBAC
    )
    assert backend.calls == []


async def test_tier3_without_approval_service_never_runs(backend, registry):
    h = ToolExecutionHarness(
        backend, registry, tools={"write_form": ToolSpec("write_form", "TIER_3_MUTATE", WriteIn)}
    )
    assert await code_of(h.execute(write())) == ErrorCode.E_RBAC and backend.calls == []
