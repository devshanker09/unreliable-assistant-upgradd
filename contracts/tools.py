"""MCP tool and data contracts (design.md §6.2 to §6.4, §6.8).

Models named in the design are reproduced exactly. The state-store tool input/output models are
``[R]`` (design §6.1 names the tools; their payloads are derived from the records in §6.3).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field, StringConstraints

from contracts.base import Sha256Hex, StrictModel, TenantId

Tier = Literal["TIER_1_READ", "TIER_2_COMPUTE", "TIER_3_MUTATE"]
ApprovalStatus = Literal["PENDING_APPROVAL", "APPROVED", "REJECTED", "EXPIRED"]
StageName = Literal["bm25", "dense", "rrf", "rerank"]


# --- 6.2 hybrid_retrieve ------------------------------------------------------------------
class HybridRetrieveIn(StrictModel):
    query: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    tenant_id: TenantId
    top_k: Annotated[int, Field(ge=1, le=4)] = 4  # rerank_k = 4 (Blueprint Gate 3)
    request_id: UUID  # idempotency key (UUIDv4, Gate 4)


class Chunk(StrictModel):
    chunk_id: Sha256Hex  # SHA-256 chunk_hash
    text: str
    source_id: str  # document ID only is ever logged
    bm25_score: float | None  # raw score preserved (Gate 3)
    cosine: float | None  # preserved (Gate 3)
    rrf_score: float
    rerank_score: Annotated[float, Field(ge=0, le=1)]  # sigmoid


class HybridRetrieveOut(StrictModel):
    chunks: Annotated[list[Chunk], Field(max_length=4)]
    top_score: Annotated[float, Field(ge=0, le=1)]
    abstain: bool  # True when top_score <= 0.42 (design A-13)
    stage_ms: dict[StageName, float]


# --- 6.3 state-store, Graphify and approval records -----------------------------------------
class SessionFact(StrictModel):
    session_id: UUID
    tenant_id: TenantId
    key: str
    value: str
    verified_at: datetime


class AuditEvent(StrictModel):
    seq: Annotated[int, Field(ge=0)]
    tenant_id: TenantId
    event_type: str
    payload_digest: Sha256Hex  # digest only: no raw PII or document text
    prev_hash: Sha256Hex  # 64 zeros for the first event
    hash: Sha256Hex  # SHA-256(prev_hash + payload), Gate 13


class ApprovalRecord(StrictModel):
    approval_id: UUID
    tenant_id: TenantId
    tool_name: str
    args_hash: Sha256Hex
    status: ApprovalStatus
    requested_at: datetime
    decided_by: str | None
    decided_at: datetime | None


class GraphifyIn(StrictModel):
    anchor: str
    tenant_id: TenantId
    depth: Annotated[int, Field(ge=0, le=2)] = 2  # at most depth 2 (Gate 17)


class GraphifyOut(StrictModel):
    nodes: list[str]
    edges: list[tuple[str, str]]
    token_estimate: Annotated[int, Field(ge=0)]


# --- state-store tool payloads [R] -----------------------------------------------------------
class SessionFactsGetIn(StrictModel):
    session_id: UUID
    tenant_id: TenantId
    key: str | None = None


class SessionFactsGetOut(StrictModel):
    facts: list[SessionFact]


class SessionFactsPutIn(StrictModel):
    fact: SessionFact


class SessionFactsPutOut(StrictModel):
    stored: bool


class AuditAppendIn(StrictModel):
    tenant_id: TenantId
    event_type: str
    payload_digest: Sha256Hex


class AuditAppendOut(StrictModel):
    event: AuditEvent


class ApprovalCreateIn(StrictModel):
    tenant_id: TenantId
    tool_name: str
    args_hash: Sha256Hex


class ApprovalCreateOut(StrictModel):
    approval: ApprovalRecord


class ApprovalGetIn(StrictModel):
    approval_id: UUID
    tenant_id: TenantId


class ApprovalGetOut(StrictModel):
    approval: ApprovalRecord | None


# --- 6.4 harness envelope --------------------------------------------------------------------
class ToolCall(StrictModel):
    tool_name: str
    args: dict[str, Any]
    tier: Tier
    idempotency_key: UUID  # UUIDv4
    tenant_id: TenantId
    user_id: str
    role: str
    trace_id: str


# --- 6.8 public endpoint contract ------------------------------------------------------------
class AgentQueryIn(StrictModel):
    tenant_id: TenantId
    user_id: str
    query: Annotated[str, StringConstraints(min_length=1, max_length=4000)]


AgentStatus = Literal[
    "ANSWERED", "ABSTAINED", "PENDING_APPROVAL", "HALTED_BREAKER", "REJECTED", "ERROR"
]


class AgentQueryOut(StrictModel):
    tenant_id: TenantId  # echoed; k6 leak check (Gate 15)
    request_id: UUID
    trace_id: str
    status: AgentStatus
    answer: str | None
    citations: list[str]  # chunk/doc IDs only
    # In-path nli_support_ratio (design §7.1); not the RAGAS faithfulness of KPI-20.
    faithfulness: Annotated[float, Field(ge=0, le=1)] | None


# --- tool name -> (input model, output model) ------------------------------------------------
TOOL_MODELS: dict[str, tuple[type[StrictModel], type[StrictModel]]] = {
    "hybrid_retrieve": (HybridRetrieveIn, HybridRetrieveOut),
    "graphify_subgraph": (GraphifyIn, GraphifyOut),
    "session_facts_get": (SessionFactsGetIn, SessionFactsGetOut),
    "session_facts_put": (SessionFactsPutIn, SessionFactsPutOut),
    "audit_append": (AuditAppendIn, AuditAppendOut),
    "approval_create": (ApprovalCreateIn, ApprovalCreateOut),
    "approval_get": (ApprovalGetIn, ApprovalGetOut),
}
