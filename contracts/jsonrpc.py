"""JSON-RPC 2.0 envelopes used on the MCP wire (design.md §6.8)."""

from __future__ import annotations

from typing import Any, Literal, Self

from pydantic import Field, model_validator

from contracts.base import StrictModel


class ToolCallParams(StrictModel):
    name: str
    arguments: dict[str, Any]


class JsonRpcRequest(StrictModel):
    jsonrpc: Literal["2.0"]
    id: str | int
    method: str
    params: dict[str, Any] | None = None


class JsonRpcErrorData(StrictModel):
    app_code: str  # a §6.7 error code
    request_id: str


class JsonRpcError(StrictModel):
    code: int
    message: str = Field(max_length=500)
    data: JsonRpcErrorData | None = None


class JsonRpcResponse(StrictModel):
    jsonrpc: Literal["2.0"]
    id: str | int | None
    result: dict[str, Any] | None = None
    error: JsonRpcError | None = None

    @model_validator(mode="after")
    def _exactly_one_of_result_or_error(self) -> Self:
        if (self.result is None) == (self.error is None):
            raise ValueError("a JSON-RPC response carries exactly one of result or error")
        return self
