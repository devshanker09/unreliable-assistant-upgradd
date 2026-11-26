"""Differential check: the committed JSON Schema files vs the Pydantic contracts (open item O-1).

For every schema we compare what an independent JSON Schema validator accepts with what the
Pydantic model accepts, over valid, mutated and boundary payloads. The Pydantic model is the source
of truth. A schema that is STRICTER than the model would reject valid client data (a defect and
never allowed here). A schema that is LOOSER is a known limit of JSON Schema and is only allowed in
the documented ``ALLOWED_LOOSER`` cases.
"""

from __future__ import annotations

import copy
import json
import uuid
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from contracts.schemas import SCHEMA_DIR, _models

H64 = "a" * 64
U = str(uuid.uuid4())
FACT = {
    "session_id": U,
    "tenant_id": "t1",
    "key": "k",
    "value": "v",
    "verified_at": "2026-01-01T00:00:00Z",
}
CHUNK = {
    "chunk_id": H64, "text": "t", "source_id": "doc-1", "bm25_score": 1.5, "cosine": 0.8,
    "rrf_score": 0.03, "rerank_score": 0.9,
}  # fmt: skip
EVENT = {
    "seq": 0,
    "tenant_id": "t1",
    "event_type": "e",
    "payload_digest": H64,
    "prev_hash": "0" * 64,
    "hash": H64,
}
APPROVAL = {
    "approval_id": U, "tenant_id": "t1", "tool_name": "x", "args_hash": H64, "status": "PENDING_APPROVAL",
    "requested_at": "2026-01-01T00:00:00Z", "decided_by": None, "decided_at": None,
}  # fmt: skip

VALID: dict[str, Any] = {
    "tool.hybrid_retrieve.input": {"query": "q", "tenant_id": "t1", "top_k": 4, "request_id": U},
    "tool.hybrid_retrieve.output": {
        "chunks": [CHUNK],
        "top_score": 0.9,
        "abstain": False,
        "stage_ms": {"bm25": 1.0, "rerank": 2.0},
    },
    "tool.graphify_subgraph.input": {"anchor": "a", "tenant_id": "t1", "depth": 2},
    "tool.graphify_subgraph.output": {
        "nodes": ["a", "b"],
        "edges": [["a", "b"]],
        "token_estimate": 10,
    },
    "tool.session_facts_get.input": {"session_id": U, "tenant_id": "t1", "key": None},
    "tool.session_facts_get.output": {"facts": [FACT]},
    "tool.session_facts_put.input": {"fact": FACT},
    "tool.session_facts_put.output": {"stored": True},
    "tool.audit_append.input": {"tenant_id": "t1", "event_type": "e", "payload_digest": H64},
    "tool.audit_append.output": {"event": EVENT},
    "tool.approval_create.input": {"tenant_id": "t1", "tool_name": "x", "args_hash": H64},
    "tool.approval_create.output": {"approval": APPROVAL},
    "tool.approval_get.input": {"approval_id": U, "tenant_id": "t1"},
    "tool.approval_get.output": {"approval": None},
    "agent_query.input": {"tenant_id": "t1", "user_id": "u", "query": "q"},
    "agent_query.output": {
        "tenant_id": "t1",
        "request_id": U,
        "trace_id": "tr",
        "status": "ANSWERED",
        "answer": "a",
        "citations": ["c"],
        "faithfulness": 0.95,
    },  # fmt: skip
    "harness.tool_call": {
        "tool_name": "hybrid_retrieve",
        "args": {"a": 1},
        "tier": "TIER_1_READ",
        "idempotency_key": U,
        "tenant_id": "t1",
        "user_id": "u",
        "role": "analyst",
        "trace_id": "tr",
    },  # fmt: skip
    "jsonrpc.request": {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "tools/call",
        "params": {"name": "x", "arguments": {}},
    },
    "jsonrpc.response": {"jsonrpc": "2.0", "id": "1", "result": {"isError": False}},
    "error_response": {"code": "E_SCHEMA", "message": "m", "request_id": "r"},
    "mcp_config": json.loads((SCHEMA_DIR.parent.parent / "mcp_config.json").read_text()),
}

WRONG_VALUES = [None, 123, -1, 1.5, "x", "", True, [], {}, ["x"], {"x": 1}]

# Cases where JSON Schema is looser than the model, by nature of JSON Schema (not a defect).
ALLOWED_LOOSER = {
    "jsonrpc.response": "exactly-one-of(result, error) is a cross-field rule (oneOf is not emitted)",
    "mcp_config": "cross-field rules (transport requirements, unique names/priorities)",
}


def walk(node: Any, path: tuple = ()):
    """Yield (path, value) for every node in a JSON structure."""
    yield path, node
    if isinstance(node, dict):
        for k, v in node.items():
            yield from walk(v, (*path, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk(v, (*path, i))


def set_at(root: Any, path: tuple, value: Any) -> Any:
    if not path:
        return value
    root = copy.deepcopy(root)
    cur = root
    for key in path[:-1]:
        cur = cur[key]
    cur[path[-1]] = value
    return root


def delete_at(root: Any, path: tuple) -> Any:
    root = copy.deepcopy(root)
    cur = root
    for key in path[:-1]:
        cur = cur[key]
    del cur[path[-1]]
    return root


def mutations(valid: Any):
    for path, _node in walk(valid):
        if path:
            yield f"wrong-type/{'.'.join(map(str, path))}", None  # placeholder, replaced below
        break
    for path, node in walk(valid):
        if path and isinstance(path[-1], str):
            yield f"remove {'.'.join(map(str, path))}", delete_at(valid, path)
        if isinstance(node, dict):
            yield (
                f"add-unknown-key at {'.'.join(map(str, path)) or '<root>'}",
                set_at(valid, path, {**node, "zz_unknown": 1}),
            )
        if path:
            for wrong in WRONG_VALUES:
                if wrong != node:
                    yield (
                        f"replace {'.'.join(map(str, path))} with {wrong!r}",
                        set_at(valid, path, wrong),
                    )
    yield "root is a list", []
    yield "root is a string", "x"


def boundary_values(schema_node: dict) -> list[Any]:
    out: list[Any] = []
    for key, delta in (("minimum", -1), ("maximum", 1)):
        if key in schema_node:
            out += [schema_node[key], schema_node[key] + delta]
    for key, delta in (("minLength", -1), ("maxLength", 1)):
        if key in schema_node:
            n = schema_node[key]
            out += ["x" * n, "x" * (n + delta)] if n + delta >= 0 else ["x" * n]
    if "maxItems" in schema_node:
        out += [["x"] * schema_node["maxItems"], ["x"] * (schema_node["maxItems"] + 1)]
    if "enum" in schema_node:
        out += list(schema_node["enum"]) + ["NOT_IN_ENUM"]
    return out


def pydantic_accepts(model, payload: Any) -> bool:
    try:
        model.model_validate_json(json.dumps(payload))
        return True
    except ValidationError:
        return False


def schema_validator(name: str) -> Draft202012Validator:
    schema = json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text())
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


NAMES = sorted(VALID)


def test_every_committed_schema_has_a_valid_sample():
    assert set(VALID) == set(_models()), "add a valid sample for every schema"


@pytest.mark.parametrize("name", NAMES)
def test_committed_schema_is_a_valid_json_schema(name):
    Draft202012Validator.check_schema(json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text()))


@pytest.mark.parametrize("name", NAMES)
def test_valid_sample_is_accepted_by_both(name):
    model = _models()[name]
    assert pydantic_accepts(model, VALID[name]), "sample is not valid for the model"
    errors = list(schema_validator(name).iter_errors(VALID[name]))
    assert errors == [], [e.message for e in errors][:3]


@pytest.mark.parametrize("name", NAMES)
def test_schema_never_rejects_what_the_model_accepts(name):
    """The dangerous direction: a schema stricter than the model would break valid clients."""
    model, validator = _models()[name], schema_validator(name)
    stricter = []
    for label, payload in mutations(VALID[name]):
        if payload is None and label.startswith("wrong-type/"):
            continue
        if pydantic_accepts(model, payload) and not validator.is_valid(payload):
            stricter.append(label)
    assert stricter == [], stricter[:5]


@pytest.mark.parametrize("name", [n for n in NAMES if n not in ALLOWED_LOOSER])
def test_schema_rejects_what_the_model_rejects(name):
    """Schema and model must agree on every mutation (except documented cross-field rules)."""
    model, validator = _models()[name], schema_validator(name)
    looser = []
    for label, payload in mutations(VALID[name]):
        if payload is None and label.startswith("wrong-type/"):
            continue
        if not pydantic_accepts(model, payload) and validator.is_valid(payload):
            looser.append(label)
    assert looser == [], looser[:8]


@pytest.mark.parametrize("name", NAMES)
def test_boundaries_agree(name):
    """Min/max/length/enum/maxItems values taken from the schema itself are enforced identically."""
    model, validator = _models()[name], schema_validator(name)
    schema = json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text())
    disagreements = []
    for path, _node in walk(VALID[name]):
        if not path or not isinstance(path[-1], str):
            continue
        # find the property's sub-schema by walking the same path through "properties"/"$defs"
        sub = _sub_schema(schema, path)
        if not sub:
            continue
        for value in boundary_values(sub):
            payload = set_at(VALID[name], path, value)
            if pydantic_accepts(model, payload) != validator.is_valid(payload):
                disagreements.append(
                    (
                        ".".join(map(str, path)),
                        value if not isinstance(value, str) else f"str[{len(value)}]",
                    )
                )
    allowed = name in ALLOWED_LOOSER
    assert disagreements == [] or allowed, disagreements[:8]


def _resolve(schema: dict, node: dict) -> dict:
    while "$ref" in node:
        node = schema["$defs"][node["$ref"].split("/")[-1]]
    if "anyOf" in node:  # Optional[...]: take the first non-null branch
        for branch in node["anyOf"]:
            if branch.get("type") != "null":
                return _resolve(schema, branch)
    return node


def _sub_schema(schema: dict, path: tuple) -> dict | None:
    node = _resolve(schema, schema)
    for key in path:
        if isinstance(key, int):
            node = _resolve(schema, node.get("items", {}))
        else:
            props = node.get("properties", {})
            if key not in props:
                return None
            node = _resolve(schema, props[key])
    return node


def test_design_constraints_are_present_in_the_committed_files():
    """Spot-check the numbers fixed by the locked design (§6.2, §6.3, Gate 3, Gate 17)."""

    def prop(name, *keys):
        node = json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text())
        for key in keys:
            node = (
                node["properties"][key] if key in node.get("properties", {}) else node["$defs"][key]
            )
        return node

    hi = json.loads((SCHEMA_DIR / "tool.hybrid_retrieve.input.schema.json").read_text())[
        "properties"
    ]
    assert (hi["query"]["minLength"], hi["query"]["maxLength"]) == (1, 2000)
    assert (hi["top_k"]["minimum"], hi["top_k"]["maximum"], hi["top_k"]["default"]) == (1, 4, 4)
    assert (
        hi["tenant_id"]["pattern"] == "^[A-Za-z0-9_-]{1,64}$"
        and hi["request_id"]["format"] == "uuid"
    )
    ho = json.loads((SCHEMA_DIR / "tool.hybrid_retrieve.output.schema.json").read_text())
    assert ho["properties"]["chunks"]["maxItems"] == 4
    chunk = ho["$defs"]["Chunk"]["properties"]
    assert chunk["chunk_id"]["pattern"] == "^[a-f0-9]{64}$"
    assert (chunk["rerank_score"]["minimum"], chunk["rerank_score"]["maximum"]) == (0, 1)
    assert (
        json.loads((SCHEMA_DIR / "tool.graphify_subgraph.input.schema.json").read_text())[
            "properties"
        ]["depth"]["maximum"]
        == 2
    )
    tier = json.loads((SCHEMA_DIR / "harness.tool_call.schema.json").read_text())["properties"][
        "tier"
    ]
    assert tier["enum"] == ["TIER_1_READ", "TIER_2_COMPUTE", "TIER_3_MUTATE"]
    for name in NAMES:
        s = json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text())
        if name != "mcp_config":  # contracts forbid unknown fields (design §6)
            assert s.get("additionalProperties") is False, name
