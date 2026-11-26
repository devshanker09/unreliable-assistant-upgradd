"""Contracts from design.md §6: strictness, bounds, JSON-mode validation, schema drift."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from contracts.base import GENESIS_HASH, validate_json_args
from contracts.errors import ErrorCode
from contracts.jsonrpc import JsonRpcRequest, JsonRpcResponse
from contracts.schemas import SCHEMA_DIR, build_schemas, stale_files
from contracts.tools import (
    TOOL_MODELS,
    AgentQueryIn,
    AgentQueryOut,
    ApprovalRecord,
    AuditEvent,
    Chunk,
    GraphifyIn,
    HybridRetrieveIn,
    HybridRetrieveOut,
    ToolCall,
)

H64 = "a" * 64
UUID4 = str(uuid.uuid4())


def chunk(**over):
    base = dict(
        chunk_id=H64, text="t", source_id="doc-1", bm25_score=1.5, cosine=0.8, rrf_score=0.03,
        rerank_score=0.9,
    )  # fmt: skip
    base.update(over)
    return base


def test_the_seven_tools_of_design_6_1_are_defined():
    assert set(TOOL_MODELS) == {
        "hybrid_retrieve", "graphify_subgraph", "session_facts_get", "session_facts_put",
        "audit_append", "approval_create", "approval_get",
    }  # fmt: skip


def test_hybrid_retrieve_input_valid_from_wire_json():
    m = validate_json_args(
        HybridRetrieveIn,
        {"query": "verify LOT-88392", "tenant_id": "tenant_7", "request_id": UUID4},
    )
    assert m.top_k == 4 and str(m.request_id) == UUID4  # default rerank_k = 4


@pytest.mark.parametrize(
    "bad",
    [
        {"query": "", "tenant_id": "t", "request_id": UUID4},
        {"query": "x" * 2001, "tenant_id": "t", "request_id": UUID4},
        {"query": "x", "tenant_id": "../etc", "request_id": UUID4},
        {"query": "x", "tenant_id": "a b", "request_id": UUID4},
        {"query": "x", "tenant_id": "t" * 65, "request_id": UUID4},
        {"query": "x", "tenant_id": "t", "request_id": "not-a-uuid"},
        {"query": "x", "tenant_id": "t", "request_id": UUID4, "top_k": 0},
        {"query": "x", "tenant_id": "t", "request_id": UUID4, "top_k": 5},
        {"query": "x", "tenant_id": "t", "request_id": UUID4, "extra": 1},
    ],
)
def test_hybrid_retrieve_input_rejects_bad_values(bad):
    with pytest.raises(ValidationError):
        validate_json_args(HybridRetrieveIn, bad)


def test_strict_mode_rejects_wrongly_typed_python_values():
    with pytest.raises(ValidationError):  # str where a UUID object is required, python mode
        HybridRetrieveIn.model_validate({"query": "x", "tenant_id": "t", "request_id": UUID4})
    with pytest.raises(ValidationError):  # int where str is required
        HybridRetrieveIn.model_validate({"query": 5, "tenant_id": "t", "request_id": uuid.uuid4()})
    ok = HybridRetrieveIn.model_validate(
        {"query": "x", "tenant_id": "t", "request_id": uuid.uuid4()}
    )
    assert ok.top_k == 4


def test_chunk_bounds():
    Chunk.model_validate(chunk())
    for over in (
        {"chunk_id": "xyz"},
        {"chunk_id": "A" * 64},
        {"rerank_score": 1.01},
        {"rerank_score": -0.1},
    ):
        with pytest.raises(ValidationError):
            Chunk.model_validate(chunk(**over))
    Chunk.model_validate(chunk(bm25_score=None, cosine=None))  # scores optional per stage


def test_hybrid_retrieve_output_holds_at_most_four_chunks():
    base = dict(top_score=0.9, abstain=False, stage_ms={"bm25": 1.0, "rerank": 2.0})
    HybridRetrieveOut.model_validate({**base, "chunks": [chunk()] * 4})
    with pytest.raises(ValidationError):
        HybridRetrieveOut.model_validate({**base, "chunks": [chunk()] * 5})
    with pytest.raises(ValidationError):
        HybridRetrieveOut.model_validate({**base, "stage_ms": {"unknown_stage": 1.0}, "chunks": []})


def test_graphify_depth_is_capped_at_two():
    assert GraphifyIn(anchor="a", tenant_id="t").depth == 2
    for depth in (-1, 3):
        with pytest.raises(ValidationError):
            GraphifyIn(anchor="a", tenant_id="t", depth=depth)


def test_audit_event_hash_fields_are_sha256_hex():
    ev = dict(
        seq=0, tenant_id="t", event_type="x", payload_digest=H64, prev_hash=GENESIS_HASH, hash=H64
    )
    AuditEvent.model_validate(ev)
    for field in ("payload_digest", "prev_hash", "hash"):
        with pytest.raises(ValidationError):
            AuditEvent.model_validate({**ev, field: "short"})
    with pytest.raises(ValidationError):
        AuditEvent.model_validate({**ev, "seq": -1})


def test_approval_status_is_restricted():
    base = dict(
        approval_id=uuid.uuid4(), tenant_id="t", tool_name="x", args_hash=H64, requested_at="2026-01-01T00:00:00Z",
        decided_by=None, decided_at=None,
    )  # fmt: skip
    json_in = json.dumps(
        {**base, "approval_id": str(base["approval_id"]), "status": "PENDING_APPROVAL"}
    )
    assert ApprovalRecord.model_validate_json(json_in).status == "PENDING_APPROVAL"
    with pytest.raises(ValidationError):
        ApprovalRecord.model_validate_json(json_in.replace("PENDING_APPROVAL", "AUTO_APPROVED"))


def test_tool_call_envelope_enforces_tiers():
    call = dict(
        tool_name="hybrid_retrieve", args={}, tier="TIER_1_READ", idempotency_key=UUID4, tenant_id="t",
        user_id="u", role="analyst", trace_id="abc",
    )  # fmt: skip
    assert validate_json_args(ToolCall, call).tier == "TIER_1_READ"
    for tier in ("TIER_0", "tier_1_read", "ADMIN"):
        with pytest.raises(ValidationError):
            validate_json_args(ToolCall, {**call, "tier": tier})


def test_agent_query_contract():
    assert AgentQueryIn(tenant_id="t", user_id="u", query="q").query == "q"
    with pytest.raises(ValidationError):
        AgentQueryIn(tenant_id="t", user_id="u", query="x" * 4001)
    out = dict(
        tenant_id="t", request_id=uuid.uuid4(), trace_id="tr", status="ABSTAINED", answer=None, citations=[],
        faithfulness=None,
    )  # fmt: skip
    assert AgentQueryOut.model_validate(out).faithfulness is None
    for bad in ({"status": "DONE"}, {"faithfulness": 1.5}):
        with pytest.raises(ValidationError):
            AgentQueryOut.model_validate({**out, **bad})


def test_jsonrpc_envelopes():
    req = JsonRpcRequest.model_validate_json(
        '{"jsonrpc":"2.0","id":"7c1f","method":"tools/call","params":{"name":"hybrid_retrieve","arguments":{}}}'
    )
    assert req.method == "tools/call"
    with pytest.raises(ValidationError):
        JsonRpcRequest.model_validate_json('{"jsonrpc":"1.0","id":1,"method":"x"}')
    ok = JsonRpcResponse.model_validate_json(
        '{"jsonrpc":"2.0","id":"1","result":{"isError":false}}'
    )
    assert ok.error is None
    err = JsonRpcResponse.model_validate_json(
        '{"jsonrpc":"2.0","id":"1","error":{"code":-32000,"message":"m","data":{"app_code":"E_SCHEMA","request_id":"r"}}}'
    )
    assert err.error.data.app_code in {c.value for c in ErrorCode}
    for bad in (
        '{"jsonrpc":"2.0","id":"1"}',
        '{"jsonrpc":"2.0","id":"1","result":{},"error":{"code":1,"message":"m"}}',
    ):
        with pytest.raises(ValidationError):
            JsonRpcResponse.model_validate_json(bad)


# ---------------------------------------------------------------- JSON Schemas (open item O-1)
def test_committed_schemas_match_the_models():
    assert stale_files() == [], "run: python -m contracts.schemas"


def test_every_tool_has_input_and_output_schema_files():
    files = {p.name for p in SCHEMA_DIR.glob("*.schema.json")}
    for tool in TOOL_MODELS:
        assert (
            f"tool.{tool}.input.schema.json" in files and f"tool.{tool}.output.schema.json" in files
        )
    assert len(files) == len(build_schemas()) == 21


def test_schemas_encode_the_design_constraints():
    s = json.loads((SCHEMA_DIR / "tool.hybrid_retrieve.input.schema.json").read_text())
    assert s["additionalProperties"] is False
    assert (
        s["properties"]["query"]["maxLength"] == 2000 and s["properties"]["query"]["minLength"] == 1
    )
    assert s["properties"]["top_k"]["maximum"] == 4 and s["properties"]["top_k"]["minimum"] == 1
    assert s["properties"]["tenant_id"]["pattern"] == "^[A-Za-z0-9_-]{1,64}$"
    g = json.loads((SCHEMA_DIR / "tool.graphify_subgraph.input.schema.json").read_text())
    assert g["properties"]["depth"]["maximum"] == 2


def test_stale_detection_works(tmp_path):
    for name, text in build_schemas().items():
        (tmp_path / name).write_text(text)
    assert stale_files(tmp_path) == []
    victim = next(iter(build_schemas()))
    (tmp_path / victim).write_text("{}")
    (tmp_path / "orphan.schema.json").write_text("{}")
    assert stale_files(tmp_path) == sorted([victim, "orphan.schema.json"])


def test_schema_dir_is_inside_the_package():
    assert Path(SCHEMA_DIR).name == "schemas" and Path(SCHEMA_DIR).parent.name == "contracts"
