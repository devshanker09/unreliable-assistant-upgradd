"""Tab 3: MCP server list, JSON-RPC payload inspector, plugin toggles."""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from contracts.base import validate_json_args
from contracts.jsonrpc import JsonRpcRequest, ToolCallParams
from contracts.mcp_config import load_mcp_config
from contracts.tools import TOOL_MODELS
from plugins.registry import PluginRegistry
from workbench.common import MCP_CONFIG, safe_url

SAMPLE_ID = "00000000-0000-4000-8000-000000000001"  # a fixed demo UUIDv4
_SAMPLES: dict[str, dict[str, Any]] = {
    "hybrid_retrieve": {"query": "What are the standard maintenance windows?", "top_k": 4,
                        "request_id": SAMPLE_ID},
    "graphify_subgraph": {"anchor": "provisioning", "depth": 2},
    "session_facts_get": {},
}  # fmt: skip


def sample_arguments(tool: str, tenant_id: str) -> dict[str, Any]:
    return {"tenant_id": tenant_id, **_SAMPLES.get(tool, {})}


def server_rows(path=MCP_CONFIG) -> list[dict[str, Any]]:
    """Server config only. URLs are shown without credentials; env/args secrets are not shown."""
    cfg = load_mcp_config(path)
    return [
        {
            "server": name, "transport": s.transport,
            "target": safe_url(s.url) if s.url else f"{s.command} (stdio child process)",
            "timeout_ms": s.timeout_ms, "pool_size": s.pool_size,
            "status": "configured (not probed)",
        }
        for name, s in cfg.mcp_servers.items()
    ]  # fmt: skip


def build_envelope(tool: str, arguments: dict[str, Any], rpc_id: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}  # fmt: skip


def _errors(exc: ValidationError) -> list[str]:
    # loc + message + type only: the offending input value is never echoed.
    return [f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['msg']} [{e['type']}]"
            for e in exc.errors(include_input=False, include_url=False)]  # fmt: skip


def validate_payload(tool: str, args_text: str, tenant_id: str) -> dict[str, Any]:
    """Build and validate a tools/call envelope. Returns {envelope, valid, errors, warnings}."""
    out: dict[str, Any] = {"envelope": None, "valid": False, "errors": [], "warnings": []}
    if tool not in TOOL_MODELS:
        out["errors"].append("unknown tool")
        return out
    try:
        args = json.loads(args_text)
    except json.JSONDecodeError as exc:
        out["errors"].append(f"arguments are not valid JSON (line {exc.lineno}, col {exc.colno})")
        return out
    if not isinstance(args, dict):
        out["errors"].append("arguments must be a JSON object")
        return out
    envelope = build_envelope(tool, args)
    out["envelope"] = envelope
    try:
        JsonRpcRequest.model_validate(envelope)
        ToolCallParams.model_validate(envelope["params"])
        validate_json_args(TOOL_MODELS[tool][0], args)
    except (ValidationError, ValueError) as exc:
        out["errors"] += _errors(exc) if isinstance(exc, ValidationError) else ["invalid arguments"]
        return out
    if args.get("tenant_id") != tenant_id:
        out["warnings"].append("arguments.tenant_id differs from the active tenant: the harness "
                               "would reject this call (tenant isolation)")  # fmt: skip
    out["valid"] = True
    return out


def plugin_rows(registry: PluginRegistry) -> list[dict[str, Any]]:
    status = registry.describe()
    return [
        {
            "plugin": c.name, "stage": c.stage, "priority": c.priority,
            "fail_closed": c.fail_closed, "status": status[c.name],
        }
        for c in registry.config.plugins
    ]  # fmt: skip


def toggle_plugin(registry: PluginRegistry, name: str, enable: bool, confirmed: bool) -> str:
    """Enable/disable. Disabling a fail-closed plugin passes force=True only with confirmation."""
    state = registry.states.get(name)
    if state is None:
        return "unknown plugin"
    if enable:
        registry.enable(name)
        return f"{name}: {registry.describe()[name]}"
    if state.config.fail_closed and not confirmed:
        return f"{name} is fail-closed: tick the confirmation box to disable it (force=True)"
    try:
        registry.disable(name, force=state.config.fail_closed and confirmed)
    except PermissionError as exc:
        return str(exc)
    return f"{name}: {registry.describe()[name]}"
