"""Generate JSON Schemas from the Pydantic contracts (design.md open item O-1).

    python -m contracts.schemas            # (re)write contracts/schemas/*.json
    python -m contracts.schemas --check    # exit 1 if the committed files are stale

The Pydantic models are the source of truth; the committed schemas exist for reviewers and for
non-Python MCP clients. A test fails if they drift.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from pydantic import BaseModel

from contracts.errors import ErrorResponse
from contracts.jsonrpc import JsonRpcRequest, JsonRpcResponse
from contracts.mcp_config import McpConfig
from contracts.tools import TOOL_MODELS, AgentQueryIn, AgentQueryOut, ToolCall

SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"


def _models() -> dict[str, type[BaseModel]]:
    out: dict[str, type[BaseModel]] = {}
    for tool, (model_in, model_out) in TOOL_MODELS.items():
        out[f"tool.{tool}.input"] = model_in
        out[f"tool.{tool}.output"] = model_out
    out.update(
        {
            "agent_query.input": AgentQueryIn,
            "agent_query.output": AgentQueryOut,
            "harness.tool_call": ToolCall,
            "jsonrpc.request": JsonRpcRequest,
            "jsonrpc.response": JsonRpcResponse,
            "error_response": ErrorResponse,
            "mcp_config": McpConfig,
        }
    )
    return out


def build_schemas() -> dict[str, str]:
    """File name -> deterministic JSON text."""
    return {
        f"{name}.schema.json": json.dumps(model.model_json_schema(), indent=2, sort_keys=True)
        + "\n"
        for name, model in sorted(_models().items())
    }


def stale_files(directory: Path = SCHEMA_DIR) -> list[str]:
    expected = build_schemas()
    problems = [
        name
        for name, text in expected.items()
        if not (directory / name).exists() or (directory / name).read_text() != text
    ]
    if directory.exists():
        problems += [p.name for p in directory.glob("*.schema.json") if p.name not in expected]
    return sorted(problems)


def main(argv: list[str]) -> int:
    if "--check" in argv:
        stale = stale_files()
        print("schemas up to date" if not stale else f"stale or unexpected: {stale}")
        return 1 if stale else 0
    SCHEMA_DIR.mkdir(exist_ok=True)
    for name, text in build_schemas().items():
        (SCHEMA_DIR / name).write_text(text)
    print(f"wrote {len(build_schemas())} schemas to {SCHEMA_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
