"""MCP host client (design.md C7): one ``ClientSession`` per server behind the harness.

Implements the harness's ``ToolBackend``. Sessions are opened from ``mcp_config.json`` (stdio child
processes, or Streamable HTTP for the state store). Routing is by tool name, so no subagent can
reach a server except through ``ToolExecutionHarness``. Timeouts raise ``TimeoutError`` (the
harness maps them to ``E_MCP_TIMEOUT`` and counts them for the circuit breaker).
"""

from __future__ import annotations

import json
import os
import re
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Any

from mcp import ClientSession, McpError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from contracts.mcp_config import McpConfig
from harness.executor import ToolBackendError

TOOL_SERVER = {
    "hybrid_retrieve": "hybrid-rag",
    "graphify_subgraph": "graphify-vault",
    "session_facts_get": "state-store",
    "session_facts_put": "state-store",
    "audit_append": "state-store",
    "approval_create": "state-store",
    "approval_get": "state-store",
}
REQUEST_TIMEOUT = 408  # JSON-RPC code the MCP SDK uses for a client-side read timeout
_CODE = re.compile(r"^(E_[A-Z_]+)\b")
_SAFE_ENV = ("PATH", "HOME", "LANG", "DATABASE_URL", "INDEXES_DIR", "MODELS_DIR", "ENV",
             "ONNX_PRECISION", "RAG_TIMEOUT_MS")  # fmt: skip


class McpHost:
    def __init__(self) -> None:
        self._sessions: dict[str, ClientSession] = {}
        self._stack = AsyncExitStack()
        self.calls_made = 0

    def add_session(self, server: str, session: ClientSession) -> None:
        self._sessions[server] = session

    @classmethod
    async def from_config(
        cls, config: McpConfig, only: set[str] | None = None, env: dict[str, str] | None = None
    ) -> McpHost:
        host = cls()
        child_env = {k: v for k, v in (env or os.environ).items() if k in _SAFE_ENV}
        try:
            for name, cfg in config.mcp_servers.items():
                if only is not None and name not in only:
                    continue
                if cfg.transport == "stdio":
                    params = StdioServerParameters(
                        command=cfg.command or "", args=cfg.args, env=child_env
                    )
                    read, write = await host._stack.enter_async_context(stdio_client(params))
                else:
                    read, write, _ = await host._stack.enter_async_context(
                        streamablehttp_client(cfg.url or "")
                    )
                session = await host._stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                host.add_session(name, session)
        except BaseException:
            await host.aclose()
            raise
        return host

    async def aclose(self) -> None:
        await self._stack.aclose()
        self._sessions.clear()

    def servers(self) -> list[str]:
        return sorted(self._sessions)

    async def call(self, tool_name: str, args: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        server = TOOL_SERVER.get(tool_name)
        session = self._sessions.get(server or "")
        if session is None:
            raise ToolBackendError("E_INTERNAL")  # server not connected: a tool failure
        self.calls_made += 1
        try:
            result = await session.call_tool(
                tool_name, args, read_timeout_seconds=timedelta(seconds=timeout_s)
            )
        except McpError as exc:
            if exc.error.code == REQUEST_TIMEOUT:  # the harness maps TimeoutError to E_MCP_TIMEOUT
                raise TimeoutError from None
            raise ToolBackendError("E_INTERNAL") from None
        if result.isError:
            text = next((c.text for c in result.content if getattr(c, "text", None)), "")
            m = _CODE.match(text)
            raise ToolBackendError(m.group(1) if m else "E_INTERNAL")  # text is never propagated
        if result.structuredContent is not None:
            return dict(result.structuredContent)
        for c in result.content:
            if getattr(c, "text", None):
                return json.loads(c.text)
        raise ToolBackendError("E_INTERNAL")
