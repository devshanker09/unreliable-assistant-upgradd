"""ToolExecutionHarness: the single choke point for tool calls (design.md §8.1, Blueprint Gate 4).

``ToolCall -> strict validation -> deterministic repair (re-validate once) -> RBAC tier check ->
UUIDv4 idempotency check -> circuit breaker -> [Tier 3: HITL] -> MCP dispatch``.

* The tier is taken from the harness's own tool registry, never trusted from the caller: a call
  that declares a lower tier than the tool really has is an RBAC failure.
* Tenant isolation: ``call.tenant_id`` must equal the ``tenant_id`` inside the arguments.
* Failures raise ``AppError`` with the §6.7 code. Messages carry no argument values.
* Observation compression (<= 180 tokens) belongs to the memory milestone (M6) and is applied by the
  loop, not here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import ValidationError

from api.errors import AppError
from contracts.base import StrictModel, validate_json_args
from contracts.errors import ErrorCode
from contracts.tools import TOOL_MODELS, ApprovalRecord, Tier, ToolCall
from harness.hitl import HitlGate
from harness.idempotency import IdempotencyStore, InMemoryIdempotencyStore, KeyReuseMismatch
from harness.rbac import DEFAULT_GRANTS, T3, is_granted
from harness.repair import repair_args
from observability import metrics
from observability.tracing import emit_stage_spans, span
from plugins.base import SecurityEvent
from plugins.circuit_breaker import CircuitBreaker, DispatchContext
from plugins.registry import PluginRegistry
from state.canonical import canonical_bytes, sha256_hex

log = logging.getLogger("harness")

PER_STEP_TIMEOUT_MS = 120.0  # [M G4]


class ToolBackend(Protocol):
    """The MCP host client (design C7). Raises ``TimeoutError`` or ``ToolBackendError``."""

    async def call(
        self, tool_name: str, args: dict[str, Any], timeout_s: float
    ) -> dict[str, Any]: ...


class ToolBackendError(Exception):
    """A tool failed. ``code`` is a §6.7 code name (e.g. ``E_INTERNAL``)."""

    def __init__(self, code: str = "E_INTERNAL") -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ToolSpec:
    name: str
    tier: Tier
    input_model: type[StrictModel]
    output_model: type[StrictModel] | None = None


def default_tools() -> dict[str, ToolSpec]:
    """Agent-callable tools. State-store writes (facts put, audit append, approval create) are
    system-internal and deliberately not callable by the agent."""

    def spec(name: str, tier: Tier) -> ToolSpec:
        i, o = TOOL_MODELS[name]
        return ToolSpec(name, tier, i, o)

    return {
        "hybrid_retrieve": spec("hybrid_retrieve", "TIER_1_READ"),
        "graphify_subgraph": spec("graphify_subgraph", "TIER_1_READ"),
        "session_facts_get": spec("session_facts_get", "TIER_1_READ"),
    }


@dataclass(frozen=True)
class HarnessResult:
    status: Literal["OK", "REPLAY", "PENDING_APPROVAL"]
    output: dict[str, Any] | None
    args_hash: str
    elapsed_ms: float
    repaired: bool = False
    approval: ApprovalRecord | None = None


def args_hash_of(args: dict[str, Any]) -> str:
    """Canonical hash of the arguments without the idempotency key (``request_id``): identical
    retries carry different keys and must still hash equal (breaker, HITL binding)."""
    stripped = {k: v for k, v in args.items() if k != "request_id"}
    return sha256_hex(canonical_bytes(stripped))


class ToolExecutionHarness:
    def __init__(
        self,
        backend: ToolBackend,
        registry: PluginRegistry,
        tools: dict[str, ToolSpec] | None = None,
        grants: dict[str, frozenset[Tier]] | None = None,
        idempotency: IdempotencyStore | None = None,
        hitl: HitlGate | None = None,
    ) -> None:
        self._backend = backend
        self._registry = registry
        self._tools = tools if tools is not None else default_tools()
        self._grants = grants if grants is not None else DEFAULT_GRANTS
        self._idem = idempotency or InMemoryIdempotencyStore()
        self._hitl = hitl

    def tier_of(self, tool_name: str) -> Tier | None:
        spec = self._tools.get(tool_name)
        return spec.tier if spec else None

    def input_fields(self, tool_name: str) -> set[str]:
        spec = self._tools.get(tool_name)
        return set(spec.input_model.model_fields) if spec else set()

    # ------------------------------------------------------------------ helpers
    def _security(self, call: ToolCall, kind: str, code: ErrorCode, rule: str) -> None:
        self._registry.audit.record(
            SecurityEvent(kind, call.trace_id, call.tenant_id, "harness", code.value, (rule,))
        )

    def _validate(self, spec: ToolSpec, args: dict[str, Any]) -> tuple[StrictModel, bool]:
        try:
            return validate_json_args(spec.input_model, args), False
        except (ValidationError, TypeError, ValueError) as first:
            fixed = repair_args(args, first) if isinstance(first, ValidationError) else None
            if fixed is None:
                raise AppError(code=ErrorCode.E_SCHEMA, detail=f"tool={spec.name}") from None
        try:  # re-validate once
            return validate_json_args(spec.input_model, fixed), True
        except (ValidationError, TypeError, ValueError):
            raise AppError(code=ErrorCode.E_SCHEMA, detail=f"tool={spec.name}") from None

    # ------------------------------------------------------------------ pipeline
    async def execute(
        self,
        call: ToolCall,
        *,
        timeout_ms: float = PER_STEP_TIMEOUT_MS,
        approval_id: UUID | None = None,
    ) -> HarnessResult:
        started = time.perf_counter()

        def elapsed() -> float:
            return (time.perf_counter() - started) * 1000

        spec = self._tools.get(call.tool_name)
        if spec is None:  # unknown tools have no grant
            self._security(call, "rbac_denied", ErrorCode.E_RBAC, "unknown_tool")
            raise AppError(code=ErrorCode.E_RBAC, detail="unknown_tool")

        # 1-2. strict validation, deterministic repair, re-validation
        with span("harness.validate", tool=spec.name):
            model, repaired = self._validate(spec, call.args)
        args = model.model_dump(mode="json")
        args_hash = args_hash_of(args)

        # 3. RBAC: the declared tier must be the real tier, and the role must hold it
        if call.tier != spec.tier or not is_granted(self._grants, call.role, spec.tier):
            self._security(call, "rbac_denied", ErrorCode.E_RBAC, f"tier:{spec.tier}")
            raise AppError(code=ErrorCode.E_RBAC, detail=f"tool={spec.name} role={call.role}")
        if args.get("tenant_id", call.tenant_id) != call.tenant_id:  # tenant isolation
            self._security(call, "rbac_denied", ErrorCode.E_RBAC, "tenant_mismatch")
            raise AppError(code=ErrorCode.E_RBAC, detail="tenant_mismatch")

        # 4. UUIDv4 idempotency key (and request_id == key where the tool has one)
        key = str(call.idempotency_key)
        if call.idempotency_key.version != 4 or args.get("request_id", key) != key:
            raise AppError(code=ErrorCode.E_SCHEMA, detail="idempotency_key")

        dctx = DispatchContext(call.trace_id, call.tenant_id, call.tool_name, args_hash)
        breaker = self._registry.active_instance("circuit_breaker")

        async def run_once() -> dict[str, Any]:
            # 5. circuit breaker
            if (rejection := self._registry.run_tool_dispatch(dctx)) is not None:
                raise rejection
            # 6. Tier 3: human approval, execution frozen until APPROVED
            if spec.tier == T3:
                await self._require_approval(call, spec, args_hash, approval_id)
            # 7. MCP dispatch
            return await self._dispatch(spec, args, timeout_ms, dctx, breaker)

        try:
            result, replayed = await self._idem.run(
                call.tenant_id, call.idempotency_key, args_hash, run_once
            )
        except KeyReuseMismatch:
            raise AppError(code=ErrorCode.E_SCHEMA, detail="idempotency_key_reuse") from None
        except _Pending as pending:
            return HarnessResult(
                "PENDING_APPROVAL", None, args_hash, elapsed(), repaired, pending.record
            )
        return HarnessResult("REPLAY" if replayed else "OK", result, args_hash, elapsed(), repaired)

    async def _require_approval(
        self, call: ToolCall, spec: ToolSpec, args_hash: str, approval_id: UUID | None
    ) -> None:
        if self._hitl is None:  # no approval service: a mutation can never run
            raise AppError(code=ErrorCode.E_RBAC, detail="no_hitl_gate")
        if approval_id is not None:
            verdict = await self._hitl.authorize(call.tenant_id, spec.name, args_hash, approval_id)
            if verdict == "approved":
                return
            if verdict == "denied":
                self._security(call, "approval_denied", ErrorCode.E_RBAC, "approval")
                raise AppError(code=ErrorCode.E_RBAC, detail="approval_not_granted")
            record = await self._hitl.get(call.tenant_id, approval_id)  # still pending
            raise _Pending(record)
        raise _Pending(await self._hitl.request(call.tenant_id, spec.name, args_hash))

    async def _dispatch(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        timeout_ms: float,
        dctx: DispatchContext,
        breaker: CircuitBreaker | None,
    ) -> dict[str, Any]:
        try:
            raw = await asyncio.wait_for(
                self._backend.call(spec.name, args, timeout_ms / 1000.0), timeout_ms / 1000.0
            )
            if spec.output_model is not None:
                spec.output_model.model_validate_json(json.dumps(raw))  # contract check only
        except (TimeoutError, asyncio.TimeoutError):  # noqa: UP041
            self._failed(breaker, dctx, "timeout")
            raise AppError(code=ErrorCode.E_MCP_TIMEOUT, detail=f"tool={spec.name}") from None
        except (ToolBackendError, ValidationError, TypeError, ValueError) as exc:
            self._failed(breaker, dctx)
            log.error("tool_failed", extra={"tool": spec.name, "error": type(exc).__name__})
            raise AppError(code=ErrorCode.E_INTERNAL, detail=f"tool={spec.name}") from None
        if breaker is not None:
            breaker.record_success(dctx)
        metrics.tool_call(spec.name, "ok")
        if isinstance(raw.get("stage_ms"), dict):
            emit_stage_spans(raw["stage_ms"])
        return raw

    def _failed(
        self, breaker: CircuitBreaker | None, dctx: DispatchContext, outcome: str = "failed"
    ) -> None:
        metrics.tool_call(dctx.tool_name, outcome)
        if breaker is not None and breaker.record_failure(dctx):
            self._registry.audit.record(
                SecurityEvent(
                    "breaker_tripped",
                    dctx.request_id,
                    dctx.tenant_id,
                    "circuit_breaker",
                    ErrorCode.E_BREAKER_OPEN.value,
                    (f"tool:{dctx.tool_name}",),
                )
            )


class _Pending(Exception):  # noqa: N818 - control flow: unwinds the idempotency wrapper
    def __init__(self, record: ApprovalRecord | None) -> None:
        super().__init__("pending")
        self.record = record
