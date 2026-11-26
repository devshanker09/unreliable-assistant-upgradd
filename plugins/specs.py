"""Pluggy hook specifications, one per lifecycle stage (design.md §11).

Only ``pre_execution`` has implementations in Milestone 2; the other specs exist so the registry
and later plugins (circuit breaker, RAGAS auditor, OTel exporter, HITL) share one contract.
"""

from __future__ import annotations

from typing import Any

import pluggy

from plugins.base import HookContext, PreExecResult

PROJECT = "unreliable_assistant"
hookspec = pluggy.HookspecMarker(PROJECT)
hookimpl = pluggy.HookimplMarker(PROJECT)
ENTRYPOINT_GROUP = "unreliable_assistant.plugins"


class LifecycleSpecs:
    @hookspec
    def pre_execution(self, ctx: HookContext) -> PreExecResult | None:
        """PRE_EXECUTION: may rewrite the text (redaction) or raise PluginRejection."""

    @hookspec
    def tool_dispatch(self, call: Any) -> None:
        """TOOL_DISPATCH: before an MCP call (circuit breaker). Raises PluginRejection to refuse."""

    @hookspec
    def post_execution(self, result: Any) -> None:
        """POST_EXECUTION: after the answer (RAGAS auditor). Milestone 9."""

    @hookspec
    def all_spans(self, span: Any) -> None:
        """ALL_SPANS: every traced span (OTel exporter). Milestone 8."""
