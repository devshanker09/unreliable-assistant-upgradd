"""mcp_config.json: values must equal the Blueprint's Gate 0 text (design.md §6.1, §11)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from contracts.mcp_config import McpConfig, load_mcp_config

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / "mcp_config.json"

# The Blueprint's JSON, transcribed from the original specification (Gate 0).
BLUEPRINT = {
    "mcpServers": {
        "hybrid-rag": {"command": "uv", "args": ["run", "mcp_servers/rag_server.py"], "transport": "stdio", "timeout_ms": 150},
        "state-store": {"url": "http://localhost:8081/mcp", "transport": "streamable-http", "pool_size": 200},
        "graphify-vault": {"command": "uv", "args": ["run", "mcp_servers/graphify_server.py"], "transport": "stdio"},
    },
    "plugins": [
        {"name": "pii_redactor", "stage": "PRE_EXECUTION", "priority": 10, "fail_closed": True},
        {"name": "injection_shield", "stage": "PRE_EXECUTION", "priority": 20, "fail_closed": True},
        {"name": "circuit_breaker", "stage": "TOOL_DISPATCH", "priority": 10, "max_identical_calls": 2},
        {"name": "ragas_auditor", "stage": "POST_EXECUTION", "priority": 10, "min_faithfulness": 0.92},
        {"name": "otel_exporter", "stage": "ALL_SPANS", "endpoint": "http://localhost:4317"},
    ],
}  # fmt: skip


def test_file_is_verbatim_blueprint():
    assert json.loads(PATH.read_text()) == BLUEPRINT


def test_loads_and_validates():
    cfg = load_mcp_config(PATH)
    assert set(cfg.mcp_servers) == {"hybrid-rag", "state-store", "graphify-vault"}
    assert cfg.mcp_servers["hybrid-rag"].timeout_ms == 150
    assert cfg.mcp_servers["state-store"].pool_size == 200
    assert cfg.mcp_servers["state-store"].transport == "streamable-http"


def test_blueprint_plugin_parameters_are_preserved():
    p = {x.name: x for x in load_mcp_config(PATH).plugins}
    assert (p["pii_redactor"].priority, p["pii_redactor"].fail_closed) == (10, True)
    assert (p["injection_shield"].priority, p["injection_shield"].fail_closed) == (20, True)
    assert (
        p["circuit_breaker"].params == {"max_identical_calls": 2}
        and not p["circuit_breaker"].fail_closed
    )
    assert p["ragas_auditor"].params == {"min_faithfulness": 0.92}
    assert (
        p["otel_exporter"].params == {"endpoint": "http://localhost:4317"}
        and p["otel_exporter"].priority is None
    )


def test_pre_execution_order_is_pii_then_injection():
    cfg = load_mcp_config(PATH)
    assert [p.name for p in cfg.plugins_for("PRE_EXECUTION")] == [
        "pii_redactor",
        "injection_shield",
    ]


def test_plugins_for_sorts_by_priority_with_unprioritized_last():
    cfg = McpConfig.model_validate(
        {
            "mcpServers": {},
            "plugins": [
                {"name": "z", "stage": "ALL_SPANS"},
                {"name": "b", "stage": "ALL_SPANS", "priority": 5},
                {"name": "a", "stage": "ALL_SPANS", "priority": 1},
            ],
        }
    )
    assert [p.name for p in cfg.plugins_for("ALL_SPANS")] == ["a", "b", "z"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c["mcpServers"]["hybrid-rag"].pop("command"),
        lambda c: c["mcpServers"]["state-store"].pop("url"),
        lambda c: c["mcpServers"]["state-store"].update(url="ftp://x"),
        lambda c: c["mcpServers"]["hybrid-rag"].update(transport="carrier-pigeon"),
        lambda c: c["mcpServers"]["hybrid-rag"].update(timeout_ms=0),
        lambda c: c["mcpServers"]["hybrid-rag"].update(surprise=1),
        lambda c: c["plugins"][0].update(stage="SOMETIME"),
        lambda c: c["plugins"].append(dict(c["plugins"][0])),  # duplicate name
        lambda c: c["plugins"][1].update(priority=10),  # duplicate priority in a stage
        lambda c: c.update(extra_top_level=True),
    ],
)
def test_invalid_configs_are_rejected(mutate):
    cfg = json.loads(json.dumps(BLUEPRINT))
    mutate(cfg)
    with pytest.raises(ValidationError):
        McpConfig.model_validate(cfg)
