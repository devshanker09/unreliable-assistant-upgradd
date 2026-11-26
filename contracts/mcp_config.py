"""Typed model and loader for ``mcp_config.json`` (design.md §6.1, §11; Blueprint Gate 0).

The file keeps the Blueprint's flat plugin entries (``{"name": ..., "max_identical_calls": 2}``);
any key that is not a known plugin field is folded into ``params`` on load.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

Stage = Literal["PRE_EXECUTION", "TOOL_DISPATCH", "POST_EXECUTION", "ALL_SPANS"]
_PLUGIN_FIELDS = {"name", "stage", "priority", "fail_closed"}


class McpServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    transport: Literal["stdio", "streamable-http"]
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    timeout_ms: int | None = Field(default=None, gt=0)
    pool_size: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _transport_requirements(self) -> Self:
        if self.transport == "stdio" and not self.command:
            raise ValueError("stdio transport requires 'command'")
        if self.transport == "streamable-http":
            parts = urlsplit(self.url or "")
            if parts.scheme not in {"http", "https"} or not parts.netloc:
                raise ValueError("streamable-http transport requires an http(s) 'url'")
        return self


class PluginConfig(BaseModel):
    # The file format is flat (extra keys such as ``max_identical_calls`` sit next to ``name``); a
    # validator folds them into ``params``. The published schema must describe the *input* shape,
    # so unknown keys are allowed there even though the parsed model forbids stray attributes.
    model_config = ConfigDict(
        extra="forbid", strict=True, json_schema_extra={"additionalProperties": True}
    )

    name: str = Field(min_length=1)
    stage: Stage
    priority: int | None = None  # lower runs first within a stage
    fail_closed: bool = False
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _fold_extra_keys_into_params(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        known = {k: v for k, v in data.items() if k in _PLUGIN_FIELDS or k == "params"}
        extra = {k: v for k, v in data.items() if k not in _PLUGIN_FIELDS and k != "params"}
        known["params"] = {**data.get("params", {}), **extra}
        return known


class McpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    mcp_servers: dict[str, McpServerConfig] = Field(alias="mcpServers")
    plugins: list[PluginConfig]

    @model_validator(mode="after")
    def _unique_names_and_order(self) -> Self:
        names = [p.name for p in self.plugins]
        if len(names) != len(set(names)):
            raise ValueError("plugin names must be unique")
        seen: set[tuple[str, int]] = set()
        for p in self.plugins:
            if p.priority is None:
                continue
            key = (p.stage, p.priority)
            if key in seen:  # a deterministic order needs distinct priorities within a stage
                raise ValueError(f"duplicate priority {p.priority} in stage {p.stage}")
            seen.add(key)
        return self

    def plugins_for(self, stage: Stage) -> list[PluginConfig]:
        """Plugins of a stage in execution order (priority ascending, name as tie-break)."""
        chosen = [p for p in self.plugins if p.stage == stage]
        return sorted(chosen, key=lambda p: (p.priority is None, p.priority or 0, p.name))


def load_mcp_config(path: str | Path) -> McpConfig:
    return McpConfig.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))
