"""Spans with the Gate 10 names, W3C TraceContext and a safe attribute policy (design.md §12).

* ``span(name, **attrs)`` is a no-op unless a tracer provider was installed (by the
  ``otel_exporter`` plugin or a test), so instrumented code never checks whether tracing is on.
* Attributes are filtered: only ids, counts, numbers and short enums are accepted. Document text,
  prompts, completions and long strings are dropped, never recorded (design §12: logs carry IDs
  only). Strings longer than 64 characters or containing whitespace are rejected.
* Retrieval stage spans are *reconstructed* from the server-reported ``stage_ms`` (the signed RAG
  server is not changed and runs in a separate process); they are back-dated children of the
  current span. They carry the server's durations, not independently timed ones.
* ``traceparent`` is accepted from the API request and continued. It is NOT forwarded into the MCP
  server processes (known limitation); the MCP spans are therefore host-side.
"""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

# Required spans (Gate 10) plus the additional [R] spans of design §12.
REQUIRED_SPANS = (
    "hook.pre", "cache.lookup", "triage.classify", "mcp.rag.bm25", "mcp.rag.biencoder",
    "mcp.rag.rrf", "mcp.rag.rerank", "agent.react.step", "llm.generate", "hook.post.ragas",
)  # fmt: skip
EXTRA_SPANS = ("verify.nli", "verify.relevance", "harness.validate")
# KPI-table aliases (design A-27) mapped to the Gate 10 names.
SPAN_ALIASES = {
    "triage": "triage.classify", "rag.bm25": "mcp.rag.bm25", "rag.dense": "mcp.rag.biencoder",
    "rag.rerank": "mcp.rag.rerank",
}  # fmt: skip
STAGE_SPAN = {
    "bm25": "mcp.rag.bm25", "dense": "mcp.rag.biencoder", "rrf": "mcp.rag.rrf",
    "rerank": "mcp.rag.rerank",
}  # fmt: skip

_SAFE_STR = re.compile(r"^[A-Za-z0-9_.:\-/]{1,64}$")
_PROPAGATOR = TraceContextTextMapPropagator()


@dataclass(frozen=True)
class SpanRecord:
    """Finished-span summary handed to ALL_SPANS plugins and kept for the workbench waterfall."""

    name: str
    trace_id: str
    duration_ms: float
    attrs: Mapping[str, Any]
    start_ns: int = 0


_provider: TracerProvider | None = None
_listeners: list[Any] = []
recent: deque[SpanRecord] = deque(maxlen=500)


def install(provider: TracerProvider | None) -> None:
    """Use ``provider`` for all spans (None disables tracing)."""
    global _provider
    _provider = provider


def add_listener(fn: Any) -> None:
    if fn not in _listeners:
        _listeners.append(fn)


def remove_listener(fn: Any) -> None:
    if fn in _listeners:
        _listeners.remove(fn)


def safe_attrs(attrs: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in attrs.items():
        if isinstance(v, bool | int | float):
            out[k] = v
        elif isinstance(v, str) and _SAFE_STR.fullmatch(v):
            out[k] = v
        # anything else (free text, lists, dicts, long strings) is dropped on purpose
    return out


def _context_from(traceparent: str | None) -> Any:
    return _PROPAGATOR.extract({"traceparent": traceparent}) if traceparent else None


def _finish(name: str, trace_id: str, start_ns: int, end_ns: int, attrs: dict[str, Any]) -> None:
    rec = SpanRecord(name, trace_id, (end_ns - start_ns) / 1e6, attrs, start_ns)
    recent.append(rec)
    for fn in list(_listeners):
        try:
            fn(rec)
        except Exception:  # noqa: S110 - a broken listener must never break a request
            pass


@contextmanager
def span(name: str, *, traceparent: str | None = None, **attrs: Any) -> Iterator[Any]:
    clean = safe_attrs(attrs)
    start = time.time_ns()
    if _provider is None:
        yield None
        _finish(name, "", start, time.time_ns(), clean)
        return
    tracer = _provider.get_tracer("unreliable_assistant")
    with tracer.start_as_current_span(name, context=_context_from(traceparent)) as sp:
        sp.set_attributes(clean)
        yield sp
        tid = format(sp.get_span_context().trace_id, "032x")
    _finish(name, tid, start, time.time_ns(), clean)


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


def emit_stage_spans(stage_ms: Mapping[str, float]) -> None:
    """Back-dated child spans for bm25 / dense / rrf / rerank from server-reported durations."""
    if not stage_ms:
        return
    now = time.time_ns()
    total = sum(max(0.0, float(v)) for v in stage_ms.values())
    cursor = now - int(total * 1e6)
    tracer = _provider.get_tracer("unreliable_assistant") if _provider else None
    tid = current_trace_id() or ""
    for stage in ("bm25", "dense", "rrf", "rerank"):
        if stage not in stage_ms:
            continue
        dur = int(max(0.0, float(stage_ms[stage])) * 1e6)
        name = STAGE_SPAN[stage]
        if tracer is not None:
            sp = tracer.start_span(name, start_time=cursor)
            sp.set_attribute("reconstructed", True)
            sp.end(end_time=cursor + dur)
        _finish(name, tid, cursor, cursor + dur, {"reconstructed": True})
        cursor += dur
