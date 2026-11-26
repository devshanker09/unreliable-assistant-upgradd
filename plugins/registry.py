"""Pluggy-based plugin registry (design.md §11, FR-02).

* Plugins are declared in ``mcp_config.json`` and created by built-in factories or, for third-party
  plugins, by entry points in the ``unreliable_assistant.plugins`` group. An entry point can never
  replace a built-in plugin (a rogue package must not swap out a guardrail).
* Within a stage, plugins run in ascending priority (PII redactor 10 before injection shield 20),
  each receiving the previous plugin's output text.
* ``fail_closed`` plugins: any unexpected error, or a failure to load, rejects the request; an
  unsanitized request never proceeds. A fail-closed plugin that is not active makes the registry
  unhealthy, and readiness reports it.
* Plugins are hot-swappable (enable/disable/replace); disabling a fail-closed plugin needs
  ``force=True`` and is recorded in the security audit sink.
* Guardrail policy (FR-02): the config MUST declare ``pii_redactor`` and ``injection_shield`` as
  fail-closed PRE_EXECUTION plugins with PII running first. A config that omits or weakens them is
  rejected at construction (``GuardrailPolicyError``), so the app reports not-ready instead of
  silently running without guardrails.
* A plugin must implement the hook of its configured stage, and a hook must return ``None`` or a
  ``PreExecResult``; anything else is treated as a plugin failure (fail-closed where configured).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Literal

import pluggy

from api.errors import AppError, app_error_for
from contracts.errors import ErrorCode
from contracts.mcp_config import McpConfig, PluginConfig, Stage, load_mcp_config
from plugins.base import (
    Finding,
    HookContext,
    LoggingAuditSink,
    PluginRejection,
    PreExecResult,
    SecurityAuditSink,
    SecurityEvent,
)
from plugins.circuit_breaker import CircuitBreaker, DispatchContext
from plugins.injection_shield import DEFAULT_THRESHOLD, InjectionShield
from plugins.otel_exporter import OtelExporter
from plugins.pii_redactor import PiiRedactor
from plugins.ragas_auditor import RagasAuditor
from plugins.specs import ENTRYPOINT_GROUP, PROJECT, LifecycleSpecs

log = logging.getLogger("plugins.registry")

PluginStatus = Literal["active", "disabled", "failed", "not_implemented"]
Factory = Callable[[PluginConfig], Any]

BUILTIN_FACTORIES: dict[str, Factory] = {
    "ragas_auditor": lambda cfg: RagasAuditor(
        min_faithfulness=float(cfg.params.get("min_faithfulness", 0.92)),
        sample_rate=float(cfg.params.get("sample_rate", 0.1)),
    ),
    "otel_exporter": lambda cfg: OtelExporter(
        endpoint=str(cfg.params.get("endpoint", "http://localhost:4317"))
    ),
    "circuit_breaker": lambda cfg: CircuitBreaker(
        max_identical_calls=int(cfg.params.get("max_identical_calls", 2)),
        cooldown_s=float(cfg.params.get("cooldown_s", 30.0)),
    ),
    "pii_redactor": lambda cfg: PiiRedactor(),
    "injection_shield": lambda cfg: InjectionShield(
        threshold=float(cfg.params.get("threshold", DEFAULT_THRESHOLD))
    ),
}
# Failure code to use when a fail-closed plugin is unavailable and no instance can tell us.
_DEFAULT_FAILURE_CODES = {
    "pii_redactor": ErrorCode.E_PII_FAIL,
    "injection_shield": ErrorCode.E_INJECTION,
}


class PluginLoadError(Exception):
    pass


class GuardrailPolicyError(Exception):
    """mcp_config.json does not satisfy the mandatory guardrail policy (design FR-02)."""


# Mandatory guardrails in required execution order (design FR-02, Blueprint Gate 0).
REQUIRED_GUARDRAILS = ("pii_redactor", "injection_shield")
_STAGE_HOOK = {
    "PRE_EXECUTION": "pre_execution",
    "TOOL_DISPATCH": "tool_dispatch",
    "POST_EXECUTION": "post_execution",
    "ALL_SPANS": "all_spans",
}


_STAGE_ARG = {
    "PRE_EXECUTION": "ctx",
    "TOOL_DISPATCH": "call",
    "POST_EXECUTION": "result",
    "ALL_SPANS": "span",
}


def enforce_guardrail_policy(config: McpConfig) -> None:
    by_name = {p.name: p for p in config.plugins}
    problems: list[str] = []
    for name in REQUIRED_GUARDRAILS:
        p = by_name.get(name)
        if p is None:
            problems.append(f"{name}: missing")
            continue
        if p.stage != "PRE_EXECUTION":
            problems.append(f"{name}: must be a PRE_EXECUTION plugin")
        if not p.fail_closed:
            problems.append(f"{name}: must be fail_closed")
        if p.priority is None:
            problems.append(f"{name}: priority is required")
    pii, inj = by_name.get(REQUIRED_GUARDRAILS[0]), by_name.get(REQUIRED_GUARDRAILS[1])
    if pii and inj and pii.priority is not None and inj.priority is not None:
        if pii.priority >= inj.priority:
            problems.append("pii_redactor must run before injection_shield (lower priority number)")
    if problems:
        raise GuardrailPolicyError("; ".join(problems))


@dataclass
class PluginState:
    config: PluginConfig
    status: PluginStatus
    instance: Any = None
    error: str | None = None  # exception class name only


@dataclass
class PreExecOutcome:
    text: str
    findings: list[Finding] = field(default_factory=list)
    timings_ms: dict[str, float] = field(default_factory=dict)
    elapsed_ms: float = 0.0  # an observation for the hook.pre span, not a performance claim
    error: AppError | None = None

    @property
    def rejected(self) -> bool:
        return self.error is not None

    def raise_for_rejection(self) -> None:
        if self.error is not None:
            raise self.error


def entry_point_factories() -> dict[str, Factory]:
    """Third-party plugin factories from entry points (name -> callable(PluginConfig))."""
    found: dict[str, Factory] = {}
    for ep in entry_points(group=ENTRYPOINT_GROUP):
        found[ep.name] = ep.load()
    return found


class PluginRegistry:
    def __init__(
        self,
        config: McpConfig,
        audit: SecurityAuditSink | None = None,
        extra_factories: dict[str, Factory] | None = None,
        enforce_guardrails: bool = True,
    ) -> None:
        # ``enforce_guardrails=False`` exists for unit tests of the registry mechanics only; the
        # application and ``from_file`` always enforce the policy.
        if enforce_guardrails:
            enforce_guardrail_policy(config)
        self.config = config
        self.audit: SecurityAuditSink = audit or LoggingAuditSink()
        self.pm = pluggy.PluginManager(PROJECT)
        self.pm.add_hookspecs(LifecycleSpecs)
        self.states: dict[str, PluginState] = {}
        self._load(extra_factories if extra_factories is not None else entry_point_factories())

    @classmethod
    def from_file(cls, path: str | Path, **kwargs: Any) -> PluginRegistry:
        return cls(load_mcp_config(path), **kwargs)

    # ------------------------------------------------------------------ loading
    def _load(self, third_party: dict[str, Factory]) -> None:
        for name in set(third_party) & set(BUILTIN_FACTORIES):
            log.warning(
                "entry_point_ignored", extra={"plugin": name, "reason": "shadows a built-in"}
            )
        for cfg in self.config.plugins:
            factory = BUILTIN_FACTORIES.get(cfg.name) or third_party.get(cfg.name)
            if factory is None:
                # Declared in the config but implemented in a later milestone (or not installed).
                status: PluginStatus = "failed" if cfg.fail_closed else "not_implemented"
                self.states[cfg.name] = PluginState(cfg, status, error="no_implementation")
                continue
            try:
                instance = factory(cfg)
                self.pm.register(instance, name=cfg.name)
                self.pm.check_pending()
                self._require_stage_hook(cfg)
                self.states[cfg.name] = PluginState(cfg, "active", instance)
            except Exception as exc:  # fail closed: record, never swallow silently
                if cfg.name in {n for n, _ in self.pm.list_name_plugin()}:
                    self.pm.unregister(name=cfg.name)
                self.states[cfg.name] = PluginState(cfg, "failed", error=type(exc).__name__)
                log.error(
                    "plugin_load_failed", extra={"plugin": cfg.name, "error": type(exc).__name__}
                )

    def _require_stage_hook(self, cfg: PluginConfig) -> None:
        """A plugin must implement the hook of the stage it is configured for."""
        hook = getattr(self.pm.hook, _STAGE_HOOK[cfg.stage])
        if not any(i.plugin_name == cfg.name for i in hook.get_hookimpls()):
            raise PluginLoadError(f"{cfg.name} does not implement {_STAGE_HOOK[cfg.stage]}")

    # ------------------------------------------------------------------ health
    @property
    def healthy(self) -> bool:
        """True when every fail-closed plugin is active."""
        return all(s.status == "active" for s in self.states.values() if s.config.fail_closed)

    def describe(self) -> dict[str, str]:
        return {name: s.status for name, s in self.states.items()}

    # ------------------------------------------------------------------ hot swap
    def disable(self, name: str, *, force: bool = False, request_id: str = "operator") -> None:
        state = self.states[name]
        if state.status != "active":
            return
        if state.config.fail_closed and not force:
            raise PermissionError(f"'{name}' is fail-closed; disabling it requires force=True")
        self.pm.unregister(name=name)
        state.status = "disabled"
        self.audit.record(SecurityEvent("plugin_toggled", request_id, "-", name, "disabled"))

    def enable(self, name: str, request_id: str = "operator") -> None:
        state = self.states[name]
        if state.status == "disabled" and state.instance is not None:
            self.pm.register(state.instance, name=name)
            state.status = "active"
            self.audit.record(SecurityEvent("plugin_toggled", request_id, "-", name, "enabled"))

    def replace(self, name: str, instance: Any) -> None:
        """Hot-swap an implementation. The new instance must satisfy the hook specs."""
        state = self.states[name]
        if state.status == "active":
            self.pm.unregister(name=name)
        try:
            self.pm.register(instance, name=name)
            self.pm.check_pending()
            self._require_stage_hook(state.config)
        except Exception:
            if name in {n for n, _ in self.pm.list_name_plugin()}:
                self.pm.unregister(name=name)
            state.status, state.error = "failed", "replace_rejected"
            raise
        state.instance, state.status, state.error = instance, "active", None

    # ------------------------------------------------------------------ dispatch
    def _ordered_active(self, stage: Stage) -> list[PluginState]:
        return [
            self.states[c.name]
            for c in self.config.plugins_for(stage)
            if self.states[c.name].status == "active"
        ]

    def run_pre_execution(self, ctx: HookContext) -> PreExecOutcome:
        started = time.perf_counter()
        outcome = PreExecOutcome(text=ctx.text)

        # A fail-closed guardrail that is broken (not merely toggled off deliberately) blocks all.
        for cfg in self.config.plugins_for("PRE_EXECUTION"):
            state = self.states[cfg.name]
            if cfg.fail_closed and state.status == "failed":
                return self._reject(
                    outcome,
                    ctx,
                    cfg.name,
                    _DEFAULT_FAILURE_CODES.get(cfg.name, ErrorCode.E_INTERNAL),
                    [],
                    started,
                )

        current = ctx
        for state in self._ordered_active("PRE_EXECUTION"):
            name = state.config.name
            t0 = time.perf_counter()
            try:
                impl = next(
                    i for i in self.pm.hook.pre_execution.get_hookimpls() if i.plugin_name == name
                )
                result = impl.function(ctx=current)
                if result is not None and not (
                    isinstance(result, PreExecResult) and isinstance(result.text, str)
                ):
                    raise TypeError("pre_execution must return None or a PreExecResult")
            except PluginRejection as rej:
                outcome.timings_ms[name] = (time.perf_counter() - t0) * 1000
                return self._reject(outcome, ctx, name, rej.code, rej.rule_ids, started)
            except Exception as exc:
                outcome.timings_ms[name] = (time.perf_counter() - t0) * 1000
                code = getattr(state.instance, "failure_code", ErrorCode.E_INTERNAL)
                if state.config.fail_closed:
                    log.error("plugin_error", extra={"plugin": name, "error": type(exc).__name__})
                    return self._reject(
                        outcome,
                        ctx,
                        name,
                        code,
                        [f"exception:{type(exc).__name__}"],
                        started,
                        kind="plugin_failed_closed",
                    )
                log.error(
                    "plugin_error_skipped", extra={"plugin": name, "error": type(exc).__name__}
                )
                continue
            outcome.timings_ms[name] = (time.perf_counter() - t0) * 1000
            if result is not None:
                outcome.text = result.text
                outcome.findings += result.findings
                current = HookContext(ctx.request_id, ctx.tenant_id, ctx.user_id, result.text)
        outcome.elapsed_ms = (time.perf_counter() - started) * 1000
        if outcome.findings:
            log.info(
                "pii_redacted",
                extra={
                    "counts": ",".join(f"{f.kind}={f.count}" for f in outcome.findings),
                    "request": ctx.request_id,
                },
            )
        return outcome

    def _reject(
        self,
        outcome: PreExecOutcome,
        ctx: HookContext,
        plugin: str,
        code: ErrorCode,
        rule_ids: list[str],
        started: float,
        kind: str = "rejected",
    ) -> PreExecOutcome:
        self.audit.record(
            SecurityEvent(kind, ctx.request_id, ctx.tenant_id, plugin, code.value, tuple(rule_ids))
        )
        # The rejected input text is dropped: callers get the error, never the text.
        outcome.text = ""
        outcome.findings = []
        outcome.error = app_error_for(code, detail=f"plugin={plugin} rules={','.join(rule_ids)}")
        outcome.elapsed_ms = (time.perf_counter() - started) * 1000
        return outcome

    def run_tool_dispatch(self, ctx: DispatchContext) -> AppError | None:
        """Run active TOOL_DISPATCH plugins in priority order; return the rejection, if any.

        A plugin that raises anything other than ``PluginRejection`` is skipped unless it is
        fail-closed (same rule as PRE_EXECUTION).
        """
        for state in self._ordered_active("TOOL_DISPATCH"):
            name = state.config.name
            try:
                impl = next(
                    i for i in self.pm.hook.tool_dispatch.get_hookimpls() if i.plugin_name == name
                )
                impl.function(call=ctx)
            except PluginRejection as rej:
                self.audit.record(
                    SecurityEvent(
                        "rejected",
                        ctx.request_id,
                        ctx.tenant_id,
                        name,
                        rej.code.value,
                        tuple(rej.rule_ids),
                    )
                )
                return app_error_for(rej.code, detail=f"plugin={name}")
            except Exception as exc:
                log.error("plugin_error", extra={"plugin": name, "error": type(exc).__name__})
                if state.config.fail_closed:
                    return app_error_for(ErrorCode.E_INTERNAL, detail=f"plugin={name}")
        return None

    def active_instance(self, name: str) -> Any | None:
        state = self.states.get(name)
        return state.instance if state and state.status == "active" else None

    def run_hook(self, stage: Stage, payload: Any) -> None:
        """Dispatch POST_EXECUTION / ALL_SPANS to active plugins in priority order.

        These stages are observers: a plugin failure is logged and skipped, never raised, so it can
        not change or block the response that was already produced.
        """
        hook = _STAGE_HOOK[stage]
        for state in self._ordered_active(stage):
            try:
                impl = next(
                    i
                    for i in getattr(self.pm.hook, hook).get_hookimpls()
                    if i.plugin_name == state.config.name
                )
                impl.function(**{_STAGE_ARG[stage]: payload})
            except Exception as exc:
                log.error(
                    "plugin_error_skipped",
                    extra={"plugin": state.config.name, "error": type(exc).__name__},
                )
