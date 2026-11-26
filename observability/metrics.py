"""Metrics instruments (design.md §12, §20). Names are what the Prometheus alert rules in
``infra/prometheus/alerts.yml`` use; ``None`` meter -> no-ops so code never checks.

With the OTel Prometheus exporter the unit ``ms`` yields the ``_milliseconds`` suffix; the exact
exported names have not been checked against a running collector (no Docker access here).
"""

from __future__ import annotations

from typing import Any

from opentelemetry.metrics import Meter

_meter: Meter | None = None
_inst: dict[str, Any] = {}


def install(meter: Meter | None) -> None:
    global _meter
    _meter = meter
    _inst.clear()


def _get(kind: str, name: str, unit: str = "", desc: str = "") -> Any:
    if _meter is None:
        return None
    if name not in _inst:
        make = _meter.create_counter if kind == "counter" else _meter.create_histogram
        _inst[name] = make(name, unit=unit, description=desc)
    return _inst[name]


def request_done(status: str, duration_ms: float) -> None:
    if (c := _get("counter", "ua_requests", "1", "agent requests by status")) is not None:
        c.add(1, {"status": status})
    if (h := _get("hist", "ua_request_duration", "ms", "end-to-end request latency")) is not None:
        h.record(duration_ms, {"status": status})


def llm_done(duration_ms: float) -> None:
    if (h := _get("hist", "ua_llm_generate", "ms", "external LLM call latency")) is not None:
        h.record(duration_ms)


def faithfulness(value: float, source: str) -> None:
    """``source``: nli (in-path) or ragas (post-response). Missing scores are not recorded."""
    if (h := _get("hist", "ua_faithfulness", "1", "faithfulness score")) is not None:
        h.record(value, {"source": source})


def tool_call(tool: str, outcome: str) -> None:
    if (c := _get("counter", "ua_tool_calls", "1", "tool calls by outcome")) is not None:
        c.add(1, {"tool": tool, "outcome": outcome})
