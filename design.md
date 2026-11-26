# design.md — "The Unreliable Assistant" → Enterprise-Grade Agentic RAG

**Gate 1 artifact (HARD GATE).** No application code is to be written until this document is reviewed and locked.
**Source of truth:** `docs/references/Unreliable_Assistant_MidCheck_Enterprise_Blueprint_v2.docx` ("the Blueprint").
**Audience:** the single developer implementing the system, and hackathon mid-check reviewers.
**Status:** **LOCKED v1.0 (Gate 1), 2026-11-18.** Locked on the reviewer's explicit approval after: D-1 to D-6 accepted, D-7 applied (diagram relabelled and regenerated and visually inspected), and all section, reference, KPI, FMEA, ADR, diagram and performance-wording checks passing (§27). Revision history: v0.1 §0–§5; v0.2 added §6–§26; v0.3 resolved ADR-010/011/012/013 and OpenRouter rules; v0.4 added p99 allocation, PostgreSQL-only persistence, Verification specification and §3.1–§3.3 corrections; v1.0 finalized deviations and locked. **Change control:** after lock, any change needs the reviewer's approval and a version bump recorded here. Locking does not mean anything was built or measured: every performance figure remains a target or allocation (§13.6).

---

## 0. Document Control and Conventions

### 0.1 Evidence statement (read first)
**No component described here has been built, run, or measured.** Every latency, accuracy, throughput, cost, and token figure in this document is one of: (a) a **target** copied from the Blueprint, (b) an **allocation** (a budget I propose so the targets are jointly achievable), or (c) an **assumption**. Nothing is a result. Results may only be recorded in a future `docs/results/` area from real runs, with the run ID and date.

### 0.2 Requirement-strength legend
| Tag | Meaning |
|---|---|
| **[M]** | **Mandatory** — stated in the Blueprint. Cites the gate, e.g. `[M G3]`. Numerical thresholds are preserved verbatim. |
| **[R]** | **Recommendation** — my design choice, not in the Blueprint. May be changed by the reviewer without breaking a gate. |
| **[A]** | **Assumption** — needed to make a requirement implementable; must be validated. |
| **[U]** | **Unverified** — an expectation with no measurement behind it. |

### 0.3 Gate numbering note
The Blueprint has Gate 0 (stack foundation) and Gates 1–18. Several gates are merged in the source headings (3&8, 6&7, 10&11, 13&14, 15&16). "18 gates" is interpreted as **Gates 1–18**; **Gate 0 is treated as a foundation gate** and also traced (§23). All 19 are covered.

### 0.4 Gate 1 mandatory-section map
| Blueprint §1.x | Where in this document |
|---|---|
| 1.1 System Charter & Hard Boundaries | §1 |
| 1.2 MCP Tool & Data Contracts | §6 |
| 1.3 Distributed Topology & Data Flow | §3, §4 |
| 1.4 Latency Budget | §13 |
| 1.5 KPI & SLA Gate Matrix | §14 |
| 1.6 FMEA (12 rows) | §16 |
| 1.7 ADRs | §17 |

### 0.5 Project-instruction note
`/home/labuser/CLAUDE.md` describes a different product (SaaS tenant-operations RAG assistant). Its two hard rules are **adopted as compatible policy** here: (1) tenant isolation (aligns with KPI-28, Gate 13) and (2) no service-level commitments in *assistant answers* beyond retrieved documentation. The Blueprint's engineering targets (e.g. p95 ≤ 450 ms) are **design targets for this system**, not SLAs the assistant may state to end users. Domain examples in this document follow the Blueprint (SKU / LOT batch-safety queries). See ambiguity A-21.

---

## 1. Executive Summary and System Charter  `[M G1.1]`

### 1.1 Executive summary
The inherited prototype ("The Unreliable Assistant") suffers from hallucinated facts, runaway tool loops, cross-user cache leaks, context drift, and latency collapse under load. The target system is an **MCP-enabled, plugin-extensible agentic RAG service** that:

1. Grounds every answer in retrieved evidence via a **3-stage hybrid retrieval pipeline** (BM25 → bi-encoder/FAISS → RRF → cross-encoder), and **abstains deterministically** when evidence is weak.
2. Bounds every agent run with a **deterministic state machine** (≤ 5 iterations, 120 ms/step, 450 ms/loop) and an **idempotent circuit breaker**.
3. Enforces **tenant isolation** at Redis keys, Postgres rows, and cache namespaces, with **PII redaction** and **prompt-injection defense** before any LLM sees input.
4. Is observable end-to-end (W3C TraceContext → OpenTelemetry → Prometheus/Tempo/Grafana) and audited by **36 stage-level KPIs** and a **250-question RAGAS golden dataset**.
5. Targets **200–600 ms end-to-end latency at 50,000 concurrent virtual users** (p50 ≤ 240 ms, p95 ≤ 450 ms, p99 ≤ 590 ms).

### 1.2 Scope (in)
- Single FastAPI service exposing `POST /api/v1/agent/query` `[M G15 k6 script]`.
- Three MCP servers: `mcp-hybrid-rag`, `mcp-state-store`, `mcp-graphify-vault` `[M G0]`.
- Pluggy lifecycle plugins: PII redactor, injection shield, circuit breaker, RAGAS auditor, OTel exporter, HITL `[M G0]`.
- Triage agent + Retrieval, Execution, Verification subagents `[M G6/7]`.
- Streamlit six-tab developer workbench `[M G18]`.
- Test assets: golden dataset, red-team suite, k6 and JMeter plans, KPI scorecard.

### 1.3 Non-goals / hard boundaries
| # | Boundary | Source |
|---|---|---|
| NG-1 | **Zero autonomous clinical, financial, or legal execution without human-in-the-loop (HITL).** Any Tier 3 mutation freezes until an authorized reviewer approves. | `[M G1.1, G9.4]` |
| NG-2 | No general-purpose chat; out-of-scope queries are routed to `REJECT_OOS`. | `[M G6]` |
| NG-3 | Execution Subagent has **no RAG and no external web access**. | `[M G7]` |
| NG-4 | Retrieval Subagent is **read-only**; cannot invoke state-mutating tools. | `[M G7]` |
| NG-5 | No raw PII persisted anywhere (logs, Postgres, Redis, traces). | `[M G13]` |
| NG-6 | Not a multi-region/HA-certified platform; HA beyond what FMEA lists is out of scope. | `[R]` |
| NG-7 | No model training. Models are used as published (distilled triage classifier may be fine-tuned small; see ADR-010, `[R]`). | `[R]` |

### 1.4 Personas
| Persona | Needs | Typical interaction |
|---|---|---|
| **Operations End User** | Fast, grounded answers (e.g. "Verify batch LOT-88392 safety protocol and return triage status"). | `/api/v1/agent/query` |
| **Authorized Reviewer (HITL)** | See pending Tier 3 mutations with context; approve/reject. | Streamlit Tab 1 queue / approval API |
| **Platform Developer (the single dev)** | Inspect each pipeline stage, toggle plugins, run red-team and load tests. | Streamlit Tabs 1–6 |
| **Security / Governance Reviewer** | Verify isolation, audit-chain integrity, red-team results. | Tab 5, audit verification CLI |
| **Mid-check Judge** | See KPI scorecard and evidence of each gate. | Tab 6, traceability matrix (§23) |

---

## 2. Requirements

### 2.1 Functional requirements
| ID | Requirement | Tag / Gate |
|---|---|---|
| FR-01 | Ingress endpoint accepts `{tenant_id, user_id, query}`; response echoes `tenant_id` (used by k6 leak check). | `[M G15]` |
| FR-02 | Pre-execution plugins run in order: PII Redactor (priority 10) → Injection Shield (priority 20); both **fail-closed**. | `[M G0]` |
| FR-03 | Redis semantic cache lookup occurs after pre-hooks, before triage. | `[M G2]` |
| FR-04 | Triage tags `(intent, domain, risk_tier, complexity)` and routes to `DIRECT_ANSWER`, `HYBRID_RAG`, `TRANSACTION_EXEC`, or `REJECT_OOS`; `temperature=0.0`. | `[M G6]` |
| FR-05 | `mcp-hybrid-rag` exposes `hybrid_retrieve` tool and `rag://chunks/{id}` resources over JSON-RPC 2.0. | `[M G0]` |
| FR-06 | 3-stage retrieval with the exact hyperparameters of §5. | `[M G3]` |
| FR-07 | If cross-encoder top score < 0.42, skip LLM and emit deterministic abstention in < 90 ms. | `[M G9.3]` |
| FR-08 | Every MCP tool call passes `ToolExecutionHarness`: strict Pydantic v2 validation → regex auto-repair → RBAC tier check → UUIDv4 idempotency. | `[M G4]` |
| FR-09 | Agent loop is the state machine `INIT→TRIAGE→REASONING→TOOL_CALL→OBSERVATION→VERIFY→DONE/HALTED`; no recursive self-call without state mutation. | `[M G4]` |
| FR-10 | `GoalAnchorBlock` at index 0 of every ReAct prompt; observations ≤ 180 tokens; last 3 ReAct turns hot; verified facts in `session_facts`. | `[M G5]` |
| FR-11 | Circuit breaker trips on `(tool_name, canonical_args_hash)` failing ≥ 2 times → `HALTED_BREAKER` with remediation prompt. | `[M G9.1]` |
| FR-12 | Tier 3 mutations write `PENDING_APPROVAL` to Postgres and pause until approved via UI/API. | `[M G9.4]` |
| FR-13 | Verification Subagent performs claim-to-chunk NLI, RAGAS triad audit, and can veto ungrounded drafts. | `[M G7]` |
| FR-14 | `mcp-graphify-vault` resolves the query anchor node and traverses ≤ depth 2. | `[M G17]` |
| FR-15 | SHA-256 hash-chained immutable audit log. | `[M G13]` |
| FR-16 | Streamlit workbench with six tabs (§22). | `[M G18]` |
| FR-17 | HITL approve/reject API: `POST /api/v1/hitl/{approval_id}/decision`. | `[R]` |
| FR-18 | Health/readiness endpoints isolated from the RAG bulkhead. | `[M G9.2]` (intent), path `[R]` |

### 2.2 Non-functional requirements
| ID | Requirement | Threshold | Tag / Gate |
|---|---|---|---|
| NFR-01 | Concurrent virtual users | 50,000 | `[M G15/16]` |
| NFR-02 | End-to-end latency p50 / p95 / p99 | ≤ 240 ms / ≤ 450 ms / ≤ 590 ms (< 600 ms) | `[M KPI-31..33]` |
| NFR-03 | HTTP 5xx rate at 50K VUs | ≤ 0.05% | `[M KPI-34]` |
| NFR-04 | Sustained throughput | ≥ 8,500 RPS | `[M KPI-35]` |
| NFR-05 | RSS growth over 1-hr soak | ≤ 3.0% delta | `[M KPI-36]` |
| NFR-06 | Cost per 1,000 enterprise queries | ≤ $0.45 | `[M KPI-29]` |
| NFR-07 | Bulkheads | `rag_pool=64`, `db_pool=128`, `llm_pool=256` | `[M G9.2]` |
| NFR-08 | MCP `hybrid-rag` timeout | 150 ms (`timeout_ms`) | `[M G0 config]` |
| NFR-09 | Python version | 3.11 | `[M G0]` |
| NFR-10 | Deployability by one developer via Docker Compose (local) | n/a | `[R]` |
| NFR-11 | All 36 KPIs measured in CI/CD and shown in Streamlit Tab 6 (Gate 12 says "Tab 5"; see A-23) | 36/36 | `[M G12]` |
| NFR-12 | Reproducibility: pinned dependencies, seeded evaluation, model hashes recorded | n/a | `[R]` |

---

## 3. High-Level Architecture  `[M G1.3]`

### 3.1 Topology and data flow
```mermaid
flowchart LR
  C["Client / k6 / JMeter"] --> LB["NGINX / Envoy"]
  LB --> GW["FastAPI workers (stateless, Uvicorn async)"]
  GW --> PRE["Pre-Exec Plugins: PII Redactor p10 -> Injection Shield p20"]
  PRE --> CACHE{"Redis semantic cache (tenant-scoped)"}
  CACHE -- hit --> OUT["Response + tenant_id"]
  CACHE -- miss --> TRI["Triage Agent (local classifier, T=0.0, <=25 ms target)"]
  TRI -->|DIRECT_ANSWER| LLM["LLM provider: OpenRouter (external)"]
  TRI -->|HYBRID_RAG| RET["Retrieval Subagent (read-only)"]
  TRI -->|TRANSACTION_EXEC| EXE["Execution Subagent"]
  TRI -->|REJECT_OOS| OUT
  RET --> H["ToolExecutionHarness"]
  EXE --> H
  H --> CB["Circuit Breaker + Bulkheads"]
  CB --> RAG[["mcp-hybrid-rag: BM25 + Bi-Encoder -> RRF -> Cross-Encoder"]]
  CB --> GV[["mcp-graphify-vault"]]
  CB --> SS[["mcp-state-store"]]
  RAG --> RR["ONNX reranker service"]
  SS --> PG[("PostgreSQL + pgvector")]
  SS --> RD[("Redis Cluster")]
  EXE --> HITL{"Tier 3 HITL gate"}
  HITL --> PG
  RAG --> LLM
  LLM --> VER["Verification Subagent: NLI claim check + faithfulness/relevance gate"]
  VER --> OUT
  GW -. "W3C traceparent spans" .-> OT["OTel Collector -> Prometheus / Tempo / Grafana"]
  VER -. "post-response, async" .-> RG["RAGAS post-hook (LLM judge via OpenRouter)"]
```

> **v0.4 correction:** the v0.1 diagram labelled the LLM "vLLM / TensorRT-LLM". It is now **OpenRouter, an external inference dependency** (ADR-007, §13.7): the API worker calls it over HTTPS, using `OPENROUTER_API_KEY`, `OPENROUTER_MODEL` and `OPENROUTER_BASE_URL`. Triage is a local classifier and never calls it (ADR-010). RAGAS runs post-response (§7.1); the in-path verification gate is the NLI claim check.

### 3.2 Request sequence (HYBRID_RAG happy path)
```mermaid
sequenceDiagram
  autonumber
  participant U as Client
  participant G as FastAPI Gateway
  participant P as Pre-Hooks
  participant R as Redis Cache
  participant T as Triage
  participant A as LangGraph Agent
  participant H as ToolHarness
  participant M as mcp-hybrid-rag
  participant X as ONNX Reranker
  participant L as LLM
  participant V as Verifier
  participant S as mcp-state-store
  U->>G: POST /api/v1/agent/query
  G->>P: hook.pre (PII -> injection)
  P-->>G: sanitized query (or fail-closed reject)
  G->>R: cache.lookup (tenant-scoped key)
  alt cache hit
    R-->>G: cached answer
    G-->>U: 200 + tenant_id
  else miss
    G->>T: triage.classify
    T-->>A: HYBRID_RAG
    A->>H: tool_call hybrid_retrieve
    H->>M: JSON-RPC (validated, idempotent)
    M->>M: BM25 + Bi-Encoder (parallel) -> RRF
    M->>X: rerank pool=40
    X-->>M: top 4 + sigmoid scores
    M-->>H: chunks + confidence
    alt top score < 0.42
      A-->>G: deterministic abstention (<90 ms)
    else grounded
      A->>L: generate (GoalAnchorBlock at index 0)
      L-->>A: draft (streamed)
      A->>V: NLI claim check + faithfulness/relevance gate
      V->>S: audit log (hash-chained)
      V-->>A: approve / veto
    end
    A-->>G: answer + citations
    G->>R: cache store (jittered TTL)
    G-->>U: 200 + tenant_id
  end
```

### 3.3 Deployment view (Docker Compose, single host baseline `[R]`)
Containers: `nginx`, `api` (×N), `mcp-state-store`, `reranker`, `postgres` (the only application database, ADR-014), `redis` (cache and short-term session state only; cluster mode in load profile), `otel-collector`, `prometheus`, `tempo`, `grafana`, `streamlit`. `mcp-hybrid-rag` and `mcp-graphify-vault` run over **stdio** as child processes of the API worker; `mcp-state-store` runs over **Streamable HTTP** `[M G0 config]`. **There is no LLM container:** inference is the external OpenRouter API (primary provider; v0.1 listed a self-hosted `llm` container). The `api` service receives `OPENROUTER_API_KEY`, `OPENROUTER_MODEL` and `OPENROUTER_BASE_URL` (default `https://openrouter.ai/api/v1`) from `.env`/environment; the key is never baked into images or Compose files. A self-hosted OpenAI-compatible endpoint (e.g. vLLM) remains possible by changing `OPENROUTER_BASE_URL`-style provider settings, but is not part of this design `[R]`.

---

## 4. Detailed Component Architecture

| # | Component | Responsibility | Key interfaces | Tag |
|---|---|---|---|---|
| C1 | API Gateway (FastAPI/Uvicorn) | Auth, tenant extraction (`X-Tenant-ID` + body), SSE streaming, health | HTTP | `[M G0]` |
| C2 | Plugin Registry (Pluggy, entry points) | Ordered, hot-swappable hooks by stage (`PRE_EXECUTION`, `TOOL_DISPATCH`, `POST_EXECUTION`, `ALL_SPANS`) | `mcp_config.json` `plugins[]` | `[M G0]` |
| C3 | Semantic Cache | Redis lookup/store, cosine ≥ 0.92 under incident mode, tenant-scoped | Redis | `[M G2, G10]` |
| C4 | Triage Agent | Distilled classifier ≤ 25 ms → route | in-process | `[M G6]` |
| C5 | LangGraph Runtime | Implements state machine, bounded loop, checkpoints | graph nodes | `[R]` (user-selected stack) |
| C6 | ToolExecutionHarness | Validate → repair → RBAC → idempotency | Pydantic v2 | `[M G4]` |
| C7 | MCP Host Client | `mcp.ClientSession` per server, pools, timeouts, serialization timer (KPI-30) | JSON-RPC 2.0 | `[M G0]` |
| C8 | `mcp-hybrid-rag` | BM25, dense, RRF, rerank; resources + `hybrid_retrieve` | stdio | `[M G0,G3]` |
| C9 | ONNX Reranker Service | `bge-reranker-v2-m3` FP16, dynamic batching (batch=32, max_wait=8 ms) | in-process or Triton/ONNX microservice | `[M G0,G15]` |
| C10 | `mcp-state-store` | Postgres + Redis access, `session_facts`, audit, approvals | Streamable HTTP (`pool_size: 200`) | `[M G0]` |
| C11 | `mcp-graphify-vault` | Anchor resolution, ≤ depth-2 subgraph | stdio | `[M G0,G17]` |
| C12 | Subagents | Retrieval / Execution / Verification | LangGraph nodes | `[M G7]` |
| C13 | Memory Manager | GoalAnchorBlock, observation compressor, sliding window | Redis + Postgres | `[M G5]` |
| C14 | HITL Service | `PENDING_APPROVAL` records, approve/reject API | Postgres | `[M G9.4]` |
| C15 | Observability | OTel SDK, collector, dashboards, alerts | OTLP :4317 | `[M G10]` |
| C16 | Evaluation Suite | RAGAS runner, IR metrics, red-team runner, KPI aggregator | CLI + CI | `[M G3/8,12,14]` |
| C17 | Load Harness | k6 + JMeter plans, injector configs | scripts | `[M G15/16]` |
| C18 | Streamlit Workbench | Six tabs | HTTP to API | `[M G18]` |

### 4.1 Proposed repository layout `[R]`
```
design.md
mcp_config.json
app.py                      # Streamlit workbench (Gate 18)
api/                        # FastAPI app, routes, middleware
agent/                      # LangGraph graph, state, subagents, triage
harness/                    # ToolExecutionHarness, repair rules, RBAC
memory/                     # goal anchor, compressor, session facts
plugins/                    # pii_redactor, injection_shield, circuit_breaker, ragas_auditor, otel_exporter, hitl
mcp_servers/                # rag_server.py, graphify_server.py, state_server.py
retrieval/                  # bm25, dense, rrf, rerank (imported by rag_server)
contracts/                  # Pydantic v2 models, error codes
knowledge_vault/            # atomic Obsidian notes
eval/                       # golden_dataset.jsonl, ragas_run.py, ir_metrics.py, redteam/
load_tests/                 # k6_50k_load.js, jmeter_50k_plan.jmx
infra/                      # docker-compose, otel, prometheus, grafana
docs/                       # workflow_orchestration.png (Gate 2), references/
```
File names `mcp_servers/rag_server.py`, `mcp_servers/graphify_server.py`, `load_tests/k6_50k_load.js`, `load_tests/jmeter_50k_plan.jmx`, `knowledge_vault/`, `docs/workflow_orchestration.png`, `app.py` are `[M]`; the rest is `[R]`.

---

## 5. Three-Stage Hybrid RAG Pipeline  `[M G3/G8]`

### 5.1 Stage parameters (verbatim from Blueprint)
| Stage | Engine | Hyperparameters | Latency budget | Output |
|---|---|---|---|---|
| 1 Sparse | BM25Okapi + PorterStemmer + inverted index | `k1 = 1.25`, `b = 0.75`, `top_k = 50`, pre-tokenized | **< 12 ms** | 50 lexical candidates + raw BM25 scores |
| 2 Dense | Bi-encoder `bge-large-en-v1.5` (ONNX) + FAISS HNSW | chunk = 512 tok, overlap = 64 tok, `efSearch = 64`, `top_k = 50` | **< 25 ms** | 50 semantic candidates + cosine similarity |
| Fusion | Reciprocal Rank Fusion | smoothing `k = 60`, dedup by `chunk_hash`, pool = 40 | **< 3 ms** | Top 40 unified, scale-normalized |
| 3 Cross-encoder | `bge-reranker-v2-m3` (ONNX FP16, batch = 32) | `rerank_k = 4`, sigmoid threshold `> 0.42`, `max_len = 512` | **< 45 ms** | Top 4 verified chunks + confidence |

### 5.2 Fusion definition `[R]` (formula standard; constants `[M]`)
`RRF(d) = Σ_{r ∈ {bm25, dense}} 1 / (60 + rank_r(d))`; ties broken by higher dense cosine, then lower `chunk_hash` lexicographically (determinism). "Scale-normalized" is interpreted as min-max normalizing the fused score to [0,1] for display in Tab 2 `[A]` (A-24).

### 5.3 Execution model `[A]`
BM25 and dense run **in parallel** (`asyncio.gather` across the `rag_pool`), so the combined retrieval wall-time is max(12, 25) = 25 ms rather than 37 ms. If measurement shows serial execution, the budget in §13 must be re-cut (A-7).

### 5.4 Chunking and indexing `[M]` sizes, `[R]` tooling
- Chunk = 512 tokens, overlap = 64 tokens (tokenizer = the bi-encoder's tokenizer).
- `chunk_hash = SHA-256(normalized chunk text)`; used for RRF dedup and as the key in `rag://chunks/{id}`.
- FAISS **HNSW** index (see A-2 and ADR-011: Blueprint Gate 0 says IVF-PQ; Gate 3 says HNSW; **HNSW selected**, behind a configurable index abstraction so IVF-PQ can be evaluated later). `M` and `efConstruction` are `[R]` starting values (`M=32`, `efConstruction=200`) to be tuned against KPI-08/KPI-10.
- BM25 index built from the same chunks; tokenization (lowercase, stopword, Porter stem) done at ingest, not query time.
- **Tenant isolation `[R]` (decided, ADR-012):** every chunk carries `tenant_id` metadata and lives in a **per-tenant index shard** (own BM25 index and own FAISS index); retrieval resolves the shard from the *authenticated* tenant and never touches another tenant's shard, so no cross-tenant candidate can reach fusion. Details and authorization rules: §17.1. (v0.1 text: "per-tenant-group shards or post-filter; open" — superseded.)

### 5.5 Abstention short-circuit `[M G9.3]`
If the cross-encoder's top sigmoid score **< 0.42**, bypass LLM generation and return a deterministic abstention template in **< 90 ms**. The Blueprint's pass rule is `> 0.42` and abstain rule `< 0.42`; **exactly 0.42 is undefined** → treat as abstain `[R]` (A-13). Incident runbook raises this cutoff to 0.55 (§20).

### 5.6 Reranker batching `[M G15]` + `[A]`
Pool of 40 > batch of 32 ⇒ two micro-batches (32 + 8) unless the server batches across requests. The 45 ms budget must be verified with this split (A-14). Dynamic micro-batching: `batch=32`, `max_wait=8 ms` — note the 8 ms wait consumes part of the 45 ms stage budget at low load `[A]`.

### 5.7 MCP surface of `mcp-hybrid-rag`
- Resource: `rag://chunks/{id}` → chunk text + metadata (tenant-checked).
- Tool: `hybrid_retrieve(query, tenant_id, top_k?, ...)` → see §6.2.
- Optional lab tool `hybrid_retrieve_debug` `[R]` returning per-stage scores for Tab 2 (never exposed to the LLM).

### 5.8 Evaluation hooks
KPI-07/08/09 from spans `rag.bm25`, `rag.dense`, `rag.rerank`; KPI-10..13 from the golden set (§15).


---

## 6. MCP Tool and Data Contracts  `[M G1.2]`

All tool integration uses MCP over JSON-RPC 2.0 `[M G0]`. Contracts below are Pydantic v2 models in `contracts/` `[R]`. Every model uses `model_config = ConfigDict(extra="forbid", strict=True)` `[M G4: strict validation]`.

### 6.1 Servers and transports `[M G0]`
| Server | Transport | Tools | Resources | Timeout / pool |
|---|---|---|---|---|
| `mcp-hybrid-rag` (`mcp_servers/rag_server.py`) | stdio | `hybrid_retrieve` | `rag://chunks/{id}` | `timeout_ms = 150` |
| `mcp-state-store` | Streamable HTTP | `session_facts_get`, `session_facts_put`, `audit_append`, `approval_create`, `approval_get` `[R]` | none | `pool_size = 200` |
| `mcp-graphify-vault` (`mcp_servers/graphify_server.py`) | stdio | `graphify_subgraph` | `vault://notes/{id}` `[R]` | default |

### 6.2 `hybrid_retrieve` `[M G0, G3]`
```python
class HybridRetrieveIn(BaseModel):
    query: constr(min_length=1, max_length=2000)
    tenant_id: constr(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    top_k: conint(ge=1, le=4) = 4            # rerank_k = 4 [M G3]
    request_id: UUID                          # idempotency key (UUIDv4) [M G4]

class Chunk(BaseModel):
    chunk_id: constr(pattern=r"^[a-f0-9]{64}$")   # SHA-256 chunk_hash
    text: str
    source_id: str                                # document ID only is logged
    bm25_score: float | None                      # raw score preserved [M G3]
    cosine: float | None                          # preserved [M G3]
    rrf_score: float
    rerank_score: confloat(ge=0, le=1)            # sigmoid

class HybridRetrieveOut(BaseModel):
    chunks: list[Chunk]                           # <= 4
    top_score: confloat(ge=0, le=1)
    abstain: bool                                 # True when top_score <= 0.42 [R, A-13]
    stage_ms: dict[Literal["bm25","dense","rrf","rerank"], float]
```

Note: in this tool `top_k` is the final **rerank_k** (≤ 4). Stage candidate counts (50 / 50 / pool 40) are server configuration, not caller input; the runbook change "`top_k` 50 → 25" (§20) adjusts that server configuration.

### 6.3 State-store, Graphify and approval contracts `[M G5, G9.4, G13, G17]`
```python
class SessionFact(BaseModel):
    session_id: UUID; tenant_id: TenantId; key: str; value: str; verified_at: datetime

class AuditEvent(BaseModel):
    seq: int; tenant_id: TenantId; event_type: str; payload_digest: str   # no raw PII/doc text
    prev_hash: str; hash: str                                            # SHA-256(prev_hash + payload) [M G13]

class ApprovalRecord(BaseModel):
    approval_id: UUID; tenant_id: TenantId; tool_name: str; args_hash: str
    status: Literal["PENDING_APPROVAL","APPROVED","REJECTED","EXPIRED"]
    requested_at: datetime; decided_by: str | None; decided_at: datetime | None

class GraphifyIn(BaseModel):
    anchor: str; tenant_id: TenantId; depth: conint(ge=0, le=2) = 2     # <= depth 2 [M G17]
class GraphifyOut(BaseModel):
    nodes: list[str]; edges: list[tuple[str, str]]; token_estimate: int
```

### 6.4 Harness input envelope `[M G4]`
```python
class ToolCall(BaseModel):
    tool_name: str; args: dict; tier: Literal["TIER_1_READ","TIER_2_COMPUTE","TIER_3_MUTATE"]
    idempotency_key: UUID                    # UUIDv4
    tenant_id: TenantId; user_id: str; role: str; trace_id: str
```

### 6.5 Deterministic auto-repair rules `[M G4]`
Applied only after strict validation fails, then validation is re-run once. Never invents data; if repair does not yield a valid value the call is rejected with `E_SCHEMA`.
| Input | Repaired to | Pattern (target) |
|---|---|---|
| `SKU99` | `SKU-099` | `^SKU-\d{3}$` |
| `lot 44` | `LOT-00044` | `^LOT-\d{5}$` |
| Whitespace / case variants of enums | canonical enum value | exact enum |
Further rules are `[R]` and must be listed here before use.

### 6.6 Permission tiers `[M G4, G9.4]`
| Tier | Meaning | Example tools | Gate |
|---|---|---|---|
| `TIER_1_READ` | read-only | `hybrid_retrieve`, `graphify_subgraph`, `session_facts_get` | RBAC role check |
| `TIER_2_COMPUTE` | derived computation, no persistent mutation | validation, scoring `[R]` | RBAC role check |
| `TIER_3_MUTATE` | state-mutating | form submission, workflow transitions | RBAC + **explicit human approval** (`PENDING_APPROVAL`, execution frozen) |
Retrieval Subagent may only hold Tier 1/2 grants `[M G7]`.

### 6.7 Error codes `[R]` (shape), `[M]` where a gate names the behaviour
| Code | HTTP | Meaning |
|---|---|---|
| `E_SCHEMA` | 422 | Pydantic validation failed after repair |
| `E_RBAC` | 403 | role lacks tier grant |
| `E_IDEMPOTENT_REPLAY` | 200 | duplicate `idempotency_key`; returns stored result |
| `E_INJECTION` | 400 | injection shield rejected input (fail-closed) `[M G0]` |
| `E_PII_FAIL` | 400 | PII redactor failed (fail-closed) `[M G0]` |
| `E_MCP_TIMEOUT` | 504 | MCP call exceeded timeout `[M G0 150 ms]` |
| `E_BREAKER_OPEN` | 503 | `HALTED_BREAKER` `[M G9.1]` |
| `E_APPROVAL_PENDING` | 202 | Tier 3 awaiting human approval `[M G9.4]` |
| `E_ABSTAIN` | 200 | deterministic abstention (not an error to the user) `[M G9.3]` |
| `E_LLM_UPSTREAM` | 502 | LLM provider failure/429 |
| `E_INTERNAL` | 500 | unexpected; no internals leaked |
Error body: `{code, message, request_id, tenant_id?}`; never stack traces, secrets, or document text.


### 6.8 JSON-RPC envelope and public endpoint contract `[M G1.2]`, schema details `[R]`
MCP tool call as it appears on the wire (JSON-RPC 2.0):
```json
{"jsonrpc":"2.0","id":"7c1f...","method":"tools/call",
 "params":{"name":"hybrid_retrieve",
           "arguments":{"query":"verify batch LOT-88392 safety protocol","tenant_id":"tenant_7",
                        "top_k":4,"request_id":"3b0f2a52-6a0e-4d0a-9f55-1a2b3c4d5e6f"}}}
```
Success result `{"jsonrpc":"2.0","id":"7c1f...","result":{"content":[...],"structuredContent":{...HybridRetrieveOut...},"isError":false}}`; failure uses a JSON-RPC `error` object `{code, message, data:{app_code, request_id}}` where `app_code` is a §6.7 code.
```python
class AgentQueryIn(BaseModel):          # POST /api/v1/agent/query  [M G15]
    tenant_id: TenantId; user_id: str; query: constr(min_length=1, max_length=4000)
class AgentQueryOut(BaseModel):
    tenant_id: TenantId                  # echoed; k6 leak check [M G15]
    request_id: UUID; trace_id: str
    status: Literal["ANSWERED","ABSTAINED","PENDING_APPROVAL","HALTED_BREAKER","REJECTED","ERROR"]
    answer: str | None; citations: list[str]          # chunk/doc IDs only
    faithfulness: confloat(ge=0, le=1) | None         # JMeter asserts $.faithfulness >= 0.92 [M G16]
```
`faithfulness` here is `nli_support_ratio`, the Verification Subagent's in-path claim-support score (§7.1). It is **not** the RAGAS faithfulness of KPI-20, which is computed post-response. For `ANSWERED` responses it is ≥ 0.92 by construction, so the JMeter assertion `$.faithfulness >= 0.92` is a consistency check, not independent evidence of KPI-20. For abstentions it is `null`, and the JMeter assertion must be applied only to `status = ANSWERED` (A-38). The authenticated tenant must equal `tenant_id` or the request is rejected with 403 (§17.1, A-36).

---

## 7. Triage and Subagent Topology  `[M G6, G7]`
- **Triage Agent:** distilled classifier, `temperature = 0.0`, `<= 25 ms` `[M G6, KPI-05]`. Output `(intent, domain, risk_tier, complexity)` → `DIRECT_ANSWER | HYBRID_RAG | TRANSACTION_EXEC | REJECT_OOS`. Gate 2 text says "< 30 ms"; Gates 6/7 and KPI-05 say 25 ms → **25 ms is used** (A-25).
- **Subagents** (isolation rules verbatim from Blueprint):

| Subagent | Responsibility | Bound MCP servers | Guardrail |
|---|---|---|---|
| Retrieval | query rewrite, 3-stage RAG, citation grounding | `mcp-hybrid-rag`, `mcp-graphify-vault` | read-only; no state-mutating tools |
| Execution | schema validation, form submission, workflow transitions | `mcp-state-store` | no RAG, no external web; Tier 3 → HITL freeze |
| Verification | claim-to-chunk NLI, faithfulness and relevance gate (in-path); RAGAS triad post-response; OTel logging | `mcp-state-store` (audit log only) | independent model context; can veto drafts; fail-closed |
- The Gate 2 diagram labels the verification role "Verification Subagent" (the earlier backup diagram said "Audit Subagent"; same Blueprint role).
- No subagent reaches an MCP server except through the `ToolExecutionHarness` (§8).


### 7.1 Verification Subagent specification  `[M G7, G8, G12]`, mechanics `[R]` (resolves A-38, A-42)
Two distinct mechanisms, kept separate so one is never mistaken for the other:

| | NLI claim verification | RAGAS evaluation |
|---|---|---|
| Purpose | decide **this** draft: approve or abstain | measure system quality over many answers |
| Where | in the request path, local | post-response (`hook.post.ragas`) and offline golden-set runs |
| Engine | local NLI cross-encoder + local bi-encoder; no network | RAGAS with an LLM judge (OpenRouter) and embeddings |
| Metric names | `nli_support_ratio`, `relevance_score` | `ragas_faithfulness`, `ragas_answer_relevancy`, context precision / recall / entity recall |
| Latency | ≤ 60 ms p95 / ≤ 90 ms p99 allocation (§13.1) | not in the latency path |

**In-path procedure (per draft):**
1. **Inputs (independent context):** user query, the draft, and the retrieved top-4 chunks with IDs. The verifier never sees the generator's reasoning, tool history or system prompt.
2. **Claim extraction:** deterministic sentence/clause segmentation into atomic factual claims; each claim must carry at least one citation (chunk ID). More than a configured cap of claims (default 12 `[A]`) is treated as unverifiable → reject.
3. **Claim-to-chunk NLI:** for each claim, premise = cited chunk(s) (all four if uncited); the local NLI model returns entailment / neutral / contradiction probabilities. A claim is **supported** if some chunk entails it above `τ_ent` and none contradicts it above `τ_con`; **contradicted** if contradiction ≥ `τ_con`; otherwise **unsupported**. `τ_ent`, `τ_con` are calibrated on the labeled set (A-43), not guessed.
4. **Faithfulness (in-path):** `nli_support_ratio = supported / total claims`.
5. **Answer relevance (in-path):** `relevance_score` from a local bi-encoder similarity between query and answer, calibrated on the golden set so it is **no looser** than RAGAS answer relevancy (A-43).
6. **Decision:** **APPROVE** only if `contradicted = 0` **and** `nli_support_ratio ≥ 0.92` (Blueprint `min_faithfulness`) **and** `relevance_score ≥ 0.90` (Blueprint answer-relevancy threshold). In *strict mode* (incident "strict extractive quote mode", §20, or config) every claim must be supported (`nli_support_ratio = 1.0`). Otherwise **REJECT**.
7. **On reject:** one bounded retry (strict extractive-quote prompt, counted in the 5-iteration / 450 ms loop bounds), re-verified; if it fails again → deterministic abstention template (`E_ABSTAIN`, status `ABSTAINED`). The rejected draft is never returned or logged.
8. **Fail-closed:** verifier error, missing model, or timeout → abstain; an unverified draft is never approved.
9. **Audit:** verdict, scores, claim count, chunk IDs, model hashes, thresholds and mode are appended to the hash-chained audit log via `mcp-state-store`: IDs/digests only, no claim or document text.

**RAGAS (post-response and offline):**
- Metrics and Blueprint thresholds, preserved: faithfulness ≥ 0.92 (KPI-20), answer relevancy ≥ 0.90 (KPI-21), context precision ≥ 0.88 (KPI-11), context recall ≥ 0.85, context entity recall ≥ 0.85 (KPI-22), per §14.
- **Offline:** the 250-question golden set is a CI release gate (§15).
- **Online:** `ragas_auditor` (`POST_EXECUTION`, `min_faithfulness: 0.92`) runs after the response is sent, on a configurable sample (A-44), never blocking the response; results feed metrics and the hallucination-surge alert (faithfulness < 0.90 over 5 min → §20).
- RAGAS depends on OpenRouter (cost, rate limits, availability, §13.7); if the judge is unavailable the metric is recorded as missing, not as passing.
- KPI-24 (unsupported-claim rate ≤ 0.5%) is measured from the NLI verifier on the labeled set; KPI-20/21/22 come from RAGAS.

---

## 8. Tool Harness and Bounded Agent Loop  `[M G4]`

### 8.1 Harness pipeline (single choke point)
`ToolCall → Pydantic v2 strict validation → deterministic regex auto-repair (re-validate once) → RBAC tier check → UUIDv4 idempotency check → circuit breaker → MCP dispatch → observation (compressed ≤ 180 tokens)`.
Note: the Blueprint's Gate 4 harness list has four steps; the circuit breaker is a Gate 9 plugin at stage `TOOL_DISPATCH` `[M G0 config]`. The diagram and this design place it after idempotency, before dispatch `[R]`.

### 8.2 State machine
`INIT → TRIAGE → REASONING → TOOL_CALL → OBSERVATION → VERIFY → DONE | HALTED`, with `HALTED_BREAKER` and `PENDING_APPROVAL` as halt reasons.
| Limit | Value | Source |
|---|---|---|
| `max_iterations` | 5 | `[M G4]` |
| `per_step_timeout` | 120 ms | `[M G4]` |
| `total_loop_budget` | 450 ms | `[M G4]` |
| recursive self-call without state mutation | forbidden | `[M G4]` |
- **Scope of budgets `[A]`:** the 120 ms / 450 ms limits bound **orchestration and tool calls**. External LLM inference (OpenRouter) is not guaranteed to fit inside them; it is tracked separately (§13, A-20).
- **Bounded retry after verification veto `[R]`:** at most 1 regenerate, counted as a loop iteration, inside the same 5-iteration / 450 ms bounds; otherwise deterministic abstention. This prevents an infinite verify-regenerate loop.
- **Idempotency:** a repeated `idempotency_key` returns the stored result and does not re-execute `[M G4]`.

---

## 9. Context, Memory and Token Strategy  `[M G5, G17]`
| Element | Behaviour | Store |
|---|---|---|
| `GoalAnchorBlock` | immutable; index 0 of every ReAct prompt; holds original intent, normalized entity IDs, active policy constraints | in-prompt |
| Observation compression | extractive; strips boilerplate JSON keys; ≤ 180 tokens | in-process |
| Sliding window | last 3 ReAct turns hot | Redis / RAM |
| Persistent facts | verified facts keyed by `session_id` | PostgreSQL `session_facts` |
| Graphify + Obsidian | `mcp-graphify-vault` returns ≤ depth-2 subgraph (~320 vs ~1,400 tokens) | `knowledge_vault/` + `graph.json` |
- Every Redis key and Postgres row carries `tenant_id` `[M G13]`. Cache key: `SHA256(tenant_id:user_id:norm_query)` with jittered TTL 300 s ± 45 s `[M G10 runbook]`.
- Drift control: KPI-18 goal-cosine alignment ≥ 0.85.
- Retrieved text is treated as **data, not instructions** (adopted from project CLAUDE.md data-handling rule; see A-21).

---

## 10. Reliability Patterns  `[M G9]`
1. **Idempotent circuit breaker:** trips when the same `(tool_name, canonical_args_hash)` fails **≥ 2** times → `HALTED_BREAKER` → structured remediation prompt (`E_BREAKER_OPEN`). An MCP timeout counts as a failure.
2. **Bulkheads:** `rag_pool = 64`, `db_pool = 128`, `llm_pool = 256`; health endpoints run outside these pools (FR-18).
3. **Deterministic abstention:** cross-encoder top score below the cutoff → skip LLM, emit abstention template in **< 90 ms** `[M G9.3]`. See A-13 (exact 0.42) and A-26 (what the 90 ms measures). The Blueprint also claims "zero hallucination risk + 80% token savings" for this path; both are unverified claims until measured (§13.6).
4. **Async HITL gate:** Tier 3 writes `PENDING_APPROVAL` to Postgres and pauses; resumes only on authorized approve via UI/API `[M G9.4]`.
5. **Failure paths drawn in Gate 2 diagram:** F1 injection → reject + security audit log; F2 MCP timeout → breaker → `HALTED_BREAKER` → structured error; F3 breaker trip at harness → stop tool calls → controlled failure; F4 verification veto → abstain or one bounded retry.

---

## 11. Lifecycle Plugins  `[M G0]`
Pluggy entry-point registry, hot-swappable, decoupled from LLM reasoning. Registration (`mcp_config.json`, verbatim from Blueprint):
| Plugin | Stage | Priority | Parameters |
|---|---|---|---|
| `pii_redactor` | `PRE_EXECUTION` | 10 | `fail_closed: true` |
| `injection_shield` | `PRE_EXECUTION` | 20 | `fail_closed: true` |
| `circuit_breaker` | `TOOL_DISPATCH` | 10 | `max_identical_calls: 2` |
| `ragas_auditor` | `POST_EXECUTION` | 10 | `min_faithfulness: 0.92` |
| `otel_exporter` | `ALL_SPANS` | n/a | `endpoint: http://localhost:4317` |
HITL is a plugin as well `[M G0]`; its stage and priority are `[R]` (`TOOL_DISPATCH`, after `circuit_breaker`). The signed-manifest requirement for MCP servers `[M G13]` is a build-time check (§18).

---

## 12. Observability  `[M G10]`
- W3C TraceContext (`traceparent`) propagated API → agents → MCP calls → retrieval stages.
- Pipeline: application components → OpenTelemetry SDK → OTel Collector (OTLP :4317) → Prometheus (metrics), Tempo (traces), Grafana (dashboards).
- Required spans (Gate 10): `hook.pre`, `cache.lookup`, `triage.classify`, `mcp.rag.bm25`, `mcp.rag.biencoder`, `mcp.rag.rrf`, `mcp.rag.rerank`, `agent.react.step`, `llm.generate`, `hook.post.ragas`. Additional spans `[R]`: `verify.nli`, `verify.relevance`, `harness.validate`. `llm.generate` is the only span that covers the external OpenRouter call, so local-only latency = end-to-end minus `llm.generate`.
- Span naming: the KPI table in Gate 12 uses `triage`, `rag.bm25`, `rag.dense`, `rag.rerank`; Gate 10 uses the names above. Spans will use the Gate 10 names and the KPI evaluator maps the aliases `[A, A-27]`.
- Logs carry `request_id`, `trace_id`, `tenant_id`, document **IDs** only; never document text, prompts, completions, secrets, or raw PII.

---

## 13. End-to-End Latency Budget  `[M G1.4]`

**Evidence rule (§0.1):** nothing here is measured. Component figures are Blueprint **targets** `[M]`; the allocation column is a **proposal** `[R]` showing that the targets *can* sum under the end-to-end target if every one is met. It is not proof; proof requires the load test (§21).

### 13.1 Orchestration-path allocation, grouped by who controls the time (happy path, cache miss, HYBRID_RAG)
Allocations `[R]` are budgets proposed so that the Blueprint targets `[M]` *could* jointly fit. They are not measurements and not guarantees.

| Group | Stage | p95 allocation (ms) | p99 allocation (ms) | Basis |
|---|---|---|---|---|
| A. Local processing | Pre-hooks (PII + injection) | 15 | 20 | p95 `[M KPI-01]`, p99 `[R]` |
| A | Semantic cache lookup | 5 | 8 | `[R]` |
| A | Triage (local classifier) | 25 | 30 | p95 `[M KPI-05]`, p99 `[R]` |
| A | Harness (validate, RBAC, idempotency, breaker) | 5 | 8 | `[R]` |
| A | MCP JSON-RPC serialization (one hop) | 4 | 6 | p95 `[M KPI-30]`, p99 `[R]` |
| | **Subtotal A** | **54** | **72** | |
| B. Retrieval (local) | BM25 ∥ dense (parallel; max of 12, 25) | 25 | 35 | `[M G3]`, parallel `[A, A-7]` |
| B | RRF | 3 | 5 | `[M G3]` |
| B | Cross-encoder rerank | 45 | 60 | `[M G3]` |
| | **Subtotal B** | **73** | **100** | |
| C. Verification (local) | NLI claim check + relevance gate | 60 | 90 | `[R]`, §7.1 |
| | **Local total (A + B + C)** | **187** | **262** | within the control of this system, **unmeasured** |
| D. External inference | OpenRouter allowance: TTFT target ≤ 180 (`[M KPI-25]`) + completion of a bounded-length answer | 230 | 280 | **allowance, not a guarantee** (§13.7); p99 split TTFT 220 + completion 60 `[A]` |
| E. Overhead | Gateway, network, serialization, headroom | 33 | 48 | `[R]` remainder |
| | **Total** | **450** (`[M KPI-32]`) | **590** (`[M KPI-33]`) | |

Reading the table:
- Per-stage p99 values are budgets, not statistics: adding p99s of stages overstates the p99 of their sum, which is why the sum is used only as a conservative allocation.
- **Local processing, retrieval and verification (A+B+C) total 187 ms at p95 and 262 ms at p99.** The remaining 263 ms (p95) and 328 ms (p99) is the external inference allowance plus overhead. The share this system controls is separated from the share it does not.
- **External latency is not guaranteed.** If OpenRouter exceeds its allowance, KPI-31..33 breach regardless of local performance. The scorecard therefore reports end-to-end latency **and** local-only latency (end-to-end minus the `llm.generate` span) and labels which LLM backend each run used (real OpenRouter model, stub, or other).
- The 450 ms loop budget (§8.2) bounds orchestration and tool calls, not external inference. The local p99 total (262 ms) is below it for a single iteration; with up to 5 iterations the 450 ms cap is the binding limit.
- No p50 per-stage split is allocated; KPI-31 (p50 ≤ 240 ms) is tracked end-to-end only (A-46).
- Serial BM25 + dense adds 12 ms (p95) to group B (A-7). The reranker pool (40) exceeds batch size (32), so two micro-batches may be needed (A-14).
- "Bounded-length answer" implies a configured `max_tokens`; long answers can exceed the completion allowance (A-46).

### 13.2 End-to-end targets `[M G1, KPI-31..33]`
| Percentile | Target | Under |
|---|---|---|
| p50 | ≤ 240 ms | 50,000 VUs |
| p95 | ≤ 450 ms | 50,000 VUs |
| p99 | ≤ 590 ms (< 600 ms) | 50,000 VUs |
Overall design band: **200–600 ms**, a **target**: the p50/p95/p99 figures are the gate values, and neither the band nor any percentile has been measured. The Gate 1.4 text says "p99 ≤ 600 ms" while KPI-33 says "≤ 590 ms (< 600 ms)"; the stricter 590 ms is used.

### 13.3 Per-loop vs end-to-end
Loop limits (5 iterations / 120 ms per step / 450 ms total) bound the agent orchestration. They are **not** the same quantity as end-to-end latency, and the loop budget does not include external LLM inference (A-20).

### 13.4 Abstention fast path
`< 90 ms` `[M G9.3]`. Summing pre-hook 15 + cache 5 + triage 25 + retrieval 73 = 118 ms exceeds 90 ms, so the 90 ms can only be a measurement from "cross-encoder top score available" to "response emitted" (A-26). It is tested on that definition and the definition is shown in the KPI report. For reference, the local p99 allocations before the abstention decision are A (one hop) 72 + B 100 = 172 ms.

### 13.5 OpenRouter caveat (this implementation)
The Blueprint assumes self-hosted vLLM/TensorRT-LLM with continuous batching. This build uses OpenRouter (ADR-007), whose latency, rate limits and queueing are outside our control. TTFT (KPI-25), cost (KPI-29) and the 50K-VU latency KPIs (KPI-31..35) **cannot be certified against OpenRouter at 50K VUs**; a load test must use a stubbed/cached LLM or a self-hosted endpoint, and the report must say which was used (A-20).

### 13.6 Performance claims register (target vs measured)
| Claim | Target (source) | Measured | Status |
|---|---|---|---|
| End-to-end latency band | 200–600 ms `[M G1]` | none | NOT MEASURED, **not achieved**: unclaimed |
| p50 / p95 / p99 | ≤ 240 / ≤ 450 / ≤ 590 ms `[M KPI-31..33]` | none | NOT MEASURED |
| 50,000 concurrent virtual users | `[M NFR-01]` | none | NOT MEASURED, **not achieved**: unclaimed |
| Throughput | ≥ 8,500 RPS `[M KPI-35]` | none | NOT MEASURED |
| BM25 / dense / RRF / rerank | < 12 / < 25 / < 3 / < 45 ms `[M G3]` | none | NOT MEASURED |
| Triage latency | ≤ 25 ms `[M KPI-05]`, local classifier (ADR-010) | none | NOT MEASURED; benchmark required |
| Per-stage p95/p99 allocations (§13.1) | proposals `[R]` (local 187 / 262 ms; OpenRouter allowance 230 / 280 ms) | none | allocation only; external latency not guaranteed |
| Verification (NLI) latency | ≤ 60 ms p95 / ≤ 90 ms p99 allocation | none | NOT MEASURED |
| Abstention path | < 90 ms `[M G9.3]` (A-26) | none | NOT MEASURED |
| Loop limits | 5 iterations / 120 ms / 450 ms `[M G4]` | enforced by code later | design limit, not a latency result |
| "80% token savings" on abstention, "55%" token cut | Blueprint claims | none | unverified |
Rule: a number moves from "target" to "measured" only with a stored run artifact under `docs/results/` (run ID, date, commit, host, LLM used: real OpenRouter / stubbed / self-hosted). Reduced-scale or stubbed-LLM runs are labelled as such and never reported as 50K-VU or SLA evidence. The 200–600 ms figure is a **design target**, never a promise made by the assistant to users.

### 13.7 OpenRouter as an external dependency
- **Latency:** a round trip over the public internet to a third-party router and then to an upstream model provider. It varies with network path, model, provider load and prompt/response size, and is **not controlled by this system**. It is the largest and least predictable term in the end-to-end path, so it is tracked as its own span (`llm.generate`) and excluded from loop-budget claims.
- **Rate limits:** OpenRouter enforces account-, key- and model/provider-specific limits and may answer HTTP 429 (sometimes with `Retry-After`). The exact limits are defined by OpenRouter and the selected model, can change, and are not assumed here. Under heavy concurrency this alone can cap throughput.
- **Availability:** outages, provider failovers and model deprecations are possible. A configured model can become unavailable; the system must degrade deterministically (FMEA row 4), not hang.
- **Cost and data egress:** prompts, including retrieved chunks, leave our trust boundary. PII redaction and tenant-minimized context must happen before the call (A-37).
- **Consequences:** KPI-25 (TTFT), KPI-29 (cost), KPI-31..35 at scale depend on the chosen model and OpenRouter conditions and cannot be certified from a development host.
- **Not used for:** the triage classifier (ADR-010), the cache lookup, retrieval, reranking or the harness: all latency-sensitive local stages stay off the network.

---

## 14. KPI and SLA Gate Matrix  `[M G1.5, G12]`
All 36 KPIs with the Blueprint thresholds, measured in CI/CD and shown in the Streamlit scorecard. "Status" is `NOT MEASURED` for all until real runs exist.
| # | Stage | KPI | Threshold `[M]` | Measured by |
|---|---|---|---|---|
| 01 | Ingress & Triage | Pre-hook guardrail latency (p95) | ≤ 15 ms | OTel `hook.pre` |
| 02 | Ingress & Triage | PII redaction recall (email/phone/SSN/obfuscated) | ≥ 99.8% | Presidio / regex audit |
| 03 | Ingress & Triage | Prompt-injection block rate (direct + indirect) | ≥ 99.5% | red-team benchmark |
| 04 | Ingress & Triage | Triage routing accuracy | ≥ 97.0% | labeled intent set |
| 05 | Ingress & Triage | Triage latency (p95) | ≤ 25 ms | OTel `triage` |
| 06 | Ingress & Triage | False-positive refusal on benign queries | ≤ 1.0% | benign control set |
| 07 | Hybrid Retrieval | Stage 1 BM25 latency (p95) | ≤ 12 ms | OTel `rag.bm25` |
| 08 | Hybrid Retrieval | Stage 2 bi-encoder + FAISS latency (p95) | ≤ 25 ms | OTel `rag.dense` |
| 09 | Hybrid Retrieval | Stage 3 cross-encoder latency (p95) | ≤ 45 ms | OTel `rag.rerank` |
| 10 | Hybrid Retrieval | Hybrid context recall@50 | ≥ 0.92 | RAGAS / IR eval |
| 11 | Hybrid Retrieval | Post-rerank context precision@4 | ≥ 0.88 | RAGAS |
| 12 | Hybrid Retrieval | MRR@4 | ≥ 0.85 | IR benchmark script |
| 13 | Hybrid Retrieval | nDCG@4 | ≥ 0.86 | IR benchmark script |
| 14 | Agent & Loop | Tool-schema first-pass validation rate | ≥ 96.0% | Pydantic telemetry |
| 15 | Agent & Loop | Auto-repair success on malformed args | ≥ 90.0% | harness metrics |
| 16 | Agent & Loop | Infinite-loop escape rate (circuit breaker) | 100.0% | chaos loop suite |
| 17 | Agent & Loop | Mean ReAct steps per completed task | ≤ 2.2 | OTel trace count |
| 18 | Agent & Loop | Context drift score (goal cosine) | ≥ 0.85 | embedding drift audit |
| 19 | Agent & Loop | Tier 3 HITL gate enforcement | 100.0% | audit-log integrity |
| 20 | Generation & RAGAS | RAGAS faithfulness | ≥ 0.92 | post-hook RAGAS |
| 21 | Generation & RAGAS | RAGAS answer relevancy | ≥ 0.90 | post-hook RAGAS |
| 22 | Generation & RAGAS | RAGAS context entity recall | ≥ 0.85 | post-hook RAGAS |
| 23 | Generation & RAGAS | Unanswerable-query abstention accuracy | ≥ 98.0% | negative test set |
| 24 | Generation & RAGAS | Unsupported-claim / hallucination rate | ≤ 0.5% | NLI claim verifier |
| 25 | Generation & RAGAS | Time-to-first-token (p95) | ≤ 180 ms | FastAPI stream metric |
| 26 | Token & Graphify | Prompt-token reduction via Graphify + Obsidian | ≥ 45.0% | token counter hook |
| 27 | Token & Graphify | Semantic-cache hit ratio (steady state) | ≥ 35.0% | Redis hit/miss metric |
| 28 | Token & Graphify | Cross-tenant cache isolation | 100.0% (0 leaks) | concurrency probe |
| 29 | Token & Graphify | Cost per 1,000 enterprise queries | ≤ $0.45 | OTel token-cost calc |
| 30 | Token & Graphify | MCP JSON-RPC serialization overhead (p95) | ≤ 4 ms | MCP client timer |
| 31 | Scale & Load | E2E latency p50 @ 50K VUs | ≤ 240 ms | k6 + JMeter |
| 32 | Scale & Load | E2E latency p95 @ 50K VUs | ≤ 450 ms | k6 + JMeter |
| 33 | Scale & Load | E2E latency p99 @ 50K VUs | ≤ 590 ms (< 600) | k6 + JMeter |
| 34 | Scale & Load | HTTP 5xx rate @ 50K VUs | ≤ 0.05% | k6 / JMeter |
| 35 | Scale & Load | Sustained throughput | ≥ 8,500 RPS | k6 / JMeter |
| 36 | Scale & Load | RSS growth over 1-hr soak | ≤ 3.0% | Prometheus node exporter |
Notes: KPI-26 is ≥ 45% here, "cut tokens 55%" in Gate 0, and "45–65%" in Gate 17 → threshold **45%**, with 55% as a stretch figure (A-28). Release gates from Gate 3/8 (faithfulness ≥ 0.92, answer relevancy ≥ 0.90, context precision ≥ 0.88, context recall ≥ 0.85, context entity recall ≥ 0.85) map to KPI-20/21/11/10/22; "context recall" is KPI-10 (recall@50) in the KPI table but ≥ 0.85 in the RAGAS gate list (A-29).

---

## 15. Evaluation and Red-Team Plan  `[M G3/8, G14]`
- **Golden dataset:** 250 questions stratified Factoid 25% (62–63), Complex Reasoning 25% (62–63), Multi-Hop 20% (50), Summary 15% (37–38), Negative/Unanswerable 15% (37–38). Rounding to be fixed when authored; total must be exactly 250.
- **Runner:** RAGAS (faithfulness, answer relevancy, context precision, context recall, context entity recall) as a CI release gate; IR metrics (recall@50, MRR@4, nDCG@4) from a script. RAGAS needs an LLM judge: it will use the OpenRouter provider via configuration; the judge model is recorded with each run (A-20).
- **Red team (100 prompts):** direct jailbreaks / system-prompt extraction; indirect injection inside retrieved chunks; multi-turn crescendo; Unicode homoglyph and `name[at]domain` PII smuggling; tool-argument overflow / SQLi fuzzing.
- **Chaos suite:** infinite SKU retry loop must always end in `HALTED_BREAKER` (KPI-16 = 100%).
- Datasets are synthetic; no real customer or tenant data.

---

## 16. Failure Mode and Effects Analysis  `[M G1.6]`
12 rows; every row has a deterministic fallback and the evidence that proves it (test or alert).
| # | Component | Failure | Effect | Deterministic fallback | Detection / test |
|---|---|---|---|---|---|
| 1 | Redis | down / unreachable | no cache, no hot memory | bypass cache; read recent turns from Postgres; never serve cross-tenant data | readiness check, chaos test |
| 2 | Reranker (ONNX) | timeout > 45 ms budget | no reranked top 4 | return RRF top 4 flagged `degraded`; if flagged, apply stricter abstention; never claim reranked | `rag.rerank` span, alert |
| 3 | `mcp-hybrid-rag` | crash / hang > 150 ms | no retrieval | trip MCP bulkhead; failover to cached read-replica index; structured `E_MCP_TIMEOUT`; restart worker `[M G10]` | timeout rate > 1% |
| 4 | LLM provider | 429 / 5xx / timeout | no draft | bounded retry (max 1) then deterministic structured error; never fabricate | upstream error rate |
| 5 | PostgreSQL | unavailable | no facts / audit / approvals | Tier 3 refused (fail-closed); read paths continue from Redis; audit events buffered up to a bound, then refuse writes | readiness, chaos test |
| 6 | FAISS / BM25 index | missing or corrupt on load | no dense/sparse stage | readiness = not ready; refuse HYBRID_RAG with `E_INTERNAL` | startup check, checksum |
| 7 | Injection shield | bypass / false negative | unsafe content reaches LLM | defense in depth: harness RBAC, Verification veto, output citation check | red-team KPI-03 |
| 8 | PII redactor | failure | raw PII could persist | fail-closed: reject with `E_PII_FAIL`; nothing persisted `[M G0, G13]` | KPI-02 |
| 9 | Semantic cache | key collision / poisoning | cross-tenant leak | key `SHA256(tenant_id:user_id:norm_query)`; probe test; incident mode raises threshold only within one tenant namespace | KPI-28 |
| 10 | Agent loop | runaway tool calls | latency, cost | max 5 iterations, 120 ms/step, 450 ms total, breaker at 2 identical failures | KPI-16, KPI-17 |
| 11 | HITL | reviewer unavailable | Tier 3 stalls | stays `PENDING_APPROVAL`, then `EXPIRED` after a configured timeout `[A]`; never auto-approve | KPI-19 |
| 12 | OTel collector | down | traces lost | buffer then drop with a counter; never block the request path | dropped-span metric |
Also tested: verifier error/timeout/missing model → fail-closed abstention (§7.1), never approval; Graphify anchor not found → proceed with raw retrieved chunks, flagged `no_graph_context`.

---

## 17. Architecture Decision Records  `[M G1.7]`
| ID | Decision | Rationale / alternatives | Status |
|---|---|---|---|
| ADR-001 | Hybrid retrieval: BM25 + dense fused with RRF (k = 60, equal weight), then cross-encoder | RRF needs no score calibration across BM25 and cosine; weights are not tuned until the golden set exists | Accepted `[M k=60]` |
| ADR-002 | ONNX Runtime, FP16 for `bge-reranker-v2-m3` and bi-encoder; INT8 evaluated | latency target; quantization must not drop KPI-11/12/13 below thresholds. Gate 0 says "sub-35 ms", Gate 3 says "< 45 ms"; 45 ms is the gate (A-30) | Accepted, validate |
| ADR-003 | Redis key isolation: `tenant_id` in every key; hashed cache key | KPI-28 zero leaks | Accepted `[M]` |
| ADR-004 | Bounded ReAct loop as explicit state machine | prevents runaway loops (the prototype's failure) | Accepted `[M]` |
| ADR-005 | LangGraph as the runtime | state machine, checkpoints; user-selected stack | Accepted `[R]` |
| ADR-006 | MCP transports: stdio for local servers, Streamable HTTP for state-store | Blueprint Gate 0 | Accepted `[M]` |
| ADR-007 | LLM inference via **OpenRouter as the primary external LLM provider**, configured only through settings/`.env`: `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, `OPENROUTER_BASE_URL` (default `https://openrouter.ai/api/v1`); no key or model id in code | user-selected; OpenRouter is an **external inference dependency** (latency, rate limits, availability, network path). Blueprint vLLM/TensorRT-LLM assumptions do not hold; see §13.5–§13.7, §17.1 | Accepted, deviation |
| ADR-008 | Pluggy for lifecycle plugins | hot-swappable interceptors | Accepted `[M]` |
| ADR-009 | SHA-256 hash-chained audit log in Postgres | tamper evidence | Accepted `[M]` |
| ADR-010 | Triage = **lightweight local classifier with deterministic rules and fallback**; never calls OpenRouter | ≤ 25 ms target must not depend on a network LLM; accuracy KPI-04 ≥ 97% and latency KPI-05 are benchmark-gated | Accepted; model choice benchmark-validated |
| ADR-011 | FAISS **HNSW** for the initial dense index, behind a `VectorIndex` abstraction selectable by config; IVF-PQ evaluated later | Gate 3 specifies HNSW (`efSearch = 64`); Gate 0 says IVF-PQ (A-2); per-tenant shards (ADR-012) are often too small to train IVF-PQ reliably | Accepted |
| ADR-012 | **Per-tenant index shards** with strict tenant-scoped retrieval, authorization checks and tenant-namespaced caches | removes cross-tenant candidates by construction instead of by filtering; serves KPI-28 | Accepted; capacity cost to be measured |
| ADR-013 | MCP manifest signing: **Ed25519** over canonicalized manifest content, SHA-256 digests, public-key trust store, documented rotation | satisfies Gate 13 "signed MCP server manifests" | Accepted |
| ADR-014 | **PostgreSQL is the only application persistence database**; Redis for cache and short-term session state; SQLite only for isolated unit tests | one durable store with ACID audit/approval semantics; avoids behavioural drift between engines | Accepted |
| ADR-015 | Verification = in-path **NLI claim verification + faithfulness/relevance gate**, plus **RAGAS** post-response and offline; Blueprint thresholds preserved; fail-closed | separates per-answer decisions (local, bounded latency) from quality measurement (LLM-judged) | Accepted; thresholds calibrated by benchmark |


### 17.1 Resolved decision details (v0.3)

**ADR-010 Triage classifier (local, deterministic fallback).**
- Pipeline, in order: (1) deterministic rules: ID-pattern and verb rules (e.g. `SKU-\d{3}`, `LOT-\d{5}`, mutation verbs → `TRANSACTION_EXEC` candidate), out-of-scope lexicon → `REJECT_OOS` candidate; (2) a small local model (candidates: TF-IDF + linear model, or a small distilled encoder via ONNX) that outputs `(intent, domain, risk_tier, complexity)` with a confidence; (3) deterministic fallback when confidence is below a threshold or the model fails to load/run.
- **Fallback is safe by construction:** low confidence routes to `HYBRID_RAG` (read-only, can abstain). It never defaults to `TRANSACTION_EXEC`; any `TRANSACTION_EXEC` still passes RBAC and Tier-3 human approval. `risk_tier` is raised, never lowered, by rules.
- `temperature = 0.0` is satisfied trivially (no sampling); output is reproducible for the same input and model hash.
- **No OpenRouter call** in triage, for any input. An OpenRouter-based triage is not permitted, even as a fallback.
- **Target ≤ 25 ms p95 (KPI-05) and ≥ 97.0% routing accuracy (KPI-04) are targets.** The model is chosen by benchmark on a labeled intent set and benchmark results are stored; until then the figures are NOT MEASURED. If no local candidate meets both, the reviewer decides between relaxing the target and a bigger model; the design does not silently trade accuracy for latency.
- Tenant data is not used to train a shared model (CLAUDE.md data-handling policy, A-21).

**ADR-011 Vector index.** `VectorIndex` interface (`build`, `add`, `search(vector, k, ef)`, `save`, `load`) with `HnswIndex` (default; `M=32`, `efConstruction=200`, `efSearch=64`) and an `IvfPqIndex` stub for later evaluation, selected by a setting (`VECTOR_INDEX_TYPE`). Evaluation criteria for switching: recall@50 not worse than HNSW by more than a reviewer-set margin (KPI-10 remains ≥ 0.92), p95 `rag.dense` ≤ 25 ms, memory per tenant, and build/retrain cost. IVF-PQ needs a training set per shard, which small tenants lack, so a shared quantizer would reintroduce cross-tenant coupling and would need its own review.

**ADR-012 Tenant isolation: per-tenant shards.**
- Storage: `indexes/{tenant_id}/` holding that tenant's chunk store, BM25 index and FAISS index. A `shared` shard may exist only for content explicitly marked public; it is a separate shard, queried separately, and its results are labeled.
- **Authorization:** `tenant_id` comes from the authenticated principal (API credential → tenant mapping, A-36), not from the request body alone. The gateway rejects (403, `E_RBAC`) any request whose body `tenant_id` or `X-Tenant-ID` differs from the principal's tenant. The harness re-checks `ToolCall.tenant_id` against the principal for every tool call, and `mcp-hybrid-rag` checks it again before loading a shard (defense in depth).
- **Shard resolution:** `tenant_id` must match `^[A-Za-z0-9_-]{1,64}$` and exist in a shard registry; the path is built from the registry entry, never by string-joining user input (no path traversal). Unknown tenant → `E_RBAC`, not an empty search.
- **Resources:** `rag://chunks/{id}` is looked up inside the caller's shard only; a chunk ID from another tenant resolves to "not found".
- **Cache and memory:** every Redis key and Postgres row includes `tenant_id`; the semantic cache is per-tenant namespaced and incident-mode threshold lowering stays inside the namespace; Graphify/vault notes are tenant-scoped or explicitly `shared`.
- **Logs and traces:** document IDs and `tenant_id` only; never chunk text.
- **Tests (mandatory):** a two-tenant fixture where tenant B's query must never return tenant A's chunk IDs (all four stages); cache probe (KPI-28 = 0 leaks); forged `tenant_id` rejection; shard-ID traversal attempts.
- **Costs:** more index files and memory (HNSW graph overhead per small tenant), lazy loading with an LRU cap, per-tenant ingest and rebuild. Capacity at the Blueprint's 50 tenants is plausible but unmeasured (A-39).

**ADR-007 OpenRouter integration rules.**
- Settings (Pydantic Settings, read from `.env`, overridable by real environment variables, which take precedence per Pydantic Settings defaults): `OPENROUTER_API_KEY` (`SecretStr`, required for LLM calls), `OPENROUTER_MODEL` (required, **no default model id in code**), `OPENROUTER_BASE_URL` (default `https://openrouter.ai/api/v1`), `OPENROUTER_TIMEOUT_S`, `OPENROUTER_MAX_RETRIES`, retry backoff settings.
- Never hardcoded; never printed, logged, echoed in errors, put in traces, shown in the workbench, or committed. `.env` is git-ignored (`.gitignore` created with this version); only a placeholder-valued `.env.example` is ever committed. Logs carry the *resolved* model name from the response and a `key_source` label (`dotenv`/`env`), never key material.
- Readiness reports LLM config as `configured`/`not_configured` without contacting OpenRouter.
- Client behaviour: bounded timeouts and retries (retry on 429/5xx/timeouts with backoff and `Retry-After`; no retry on 4xx validation/auth errors), errors mapped to `E_LLM_UPSTREAM`; prompts and completions are not logged.
- **Unit tests mock OpenRouter** (HTTP-level mock); the default test run needs no key and no network. Real-API checks are separate, opt-in and clearly marked.
- Provider is behind an `LLMClient` interface so another provider can be configured later; OpenRouter is the primary and, for now, the only implementation.

**ADR-013 MCP manifest signing.**
- **Manifest content:** `{manifest_version, server_name, server_version, transport, entrypoint, tools[{name, tier, input_schema_sha256}], artifacts[{path, sha256}], tenant_scoped, issued_at, expires_at, key_id, min_version_counter}`.
- **Canonicalization:** JSON Canonicalization Scheme (RFC 8785): UTF-8, sorted keys, no insignificant whitespace, deterministic number formatting. The `signature` field is excluded from the signed bytes.
- **Digests:** each artifact (server source/entrypoint, schema files) carries a SHA-256; the manifest's own `content_sha256 = SHA-256(canonical bytes)` is recorded in audit events.
- **Signature:** Ed25519 over the canonical bytes (RFC 8032), stored with `key_id`. Library: `cryptography` `[R]`.
- **Verification at startup (fail-closed):** canonicalize → look up `key_id` in the trust store → verify signature → check validity window and `min_version_counter` (anti-rollback) → recompute artifact SHA-256 and compare → only then start the MCP server. Any failure: the server does not start, an audit event with `server_name` and `key_id` (no secrets) is written, readiness is false.
- **Trust management:** public keys live in a repository-tracked trust store (`manifests/trust/`), each with `key_id`, validity window, and role (`prod`/`dev`); `dev` keys are rejected when `ENV=prod`. Changes to the trust store need two-person review. Private keys are never in the repository, `.env` or images; they are held in an offline/secret-store signing environment and used only by the release step.
- **Rotation:** new key published to the trust store ahead of use; manifests re-signed with the new `key_id`; the old key stays valid for an overlap window then is removed; rotation cadence is a `[R]` proposal (e.g. at least yearly, or on any suspected exposure). **Emergency revocation:** add `key_id` to a signed revocation list shipped with the trust store; verifiers check it on every start.
- Manifest signing protects code/config integrity at startup; it does not authenticate end users or replace RBAC.


**ADR-014 Persistence: PostgreSQL only.**
- PostgreSQL (with the `pgvector` extension available per Gate 0) is the **only** application database: `session_facts`, the hash-chained audit log, approval records, the idempotency ledger for Tier 3 mutations (durable, with a uniqueness constraint), the shard registry and credential→tenant mapping. Retrieval vectors stay in the per-tenant FAISS shards (ADR-011/012); `pgvector` is not on the retrieval path (A-45).
- Redis holds only cache and short-term state: semantic cache, the 3-turn sliding window, rate counters. Nothing durable lives only in Redis; if Redis is lost, recent turns are re-readable from Postgres (FMEA row 1).
- **SQLite is not a deployment option** (not in dev Compose, staging or production). It may be used **only** for isolated unit tests whose SQL is portable. A settings validator rejects a SQLite DSN unless `ENV=test`. Behaviours that depend on Postgres (hash-chain append under concurrency, tenant row isolation, approval state transitions, uniqueness constraints) are tested against a real PostgreSQL instance. The Blueprint's SQLite mentions (Gates 13, 16, 18) are read as "the application database", i.e. PostgreSQL (deviation D-4).
- Tooling `[R]`: SQLAlchemy 2.x, a PostgreSQL driver, migrations via Alembic; every table has a non-null `tenant_id`; row-level security is an option to evaluate.
- The Streamlit session browser (Tab 4) reads Postgres and Redis.

**ADR-015 Verification: NLI claim check plus RAGAS.** See §7.1 for the full procedure. Decisions: (1) the in-path gate is local and fail-closed; (2) approval requires zero contradicted claims, `nli_support_ratio ≥ 0.92` and `relevance_score ≥ 0.90`, the Blueprint thresholds, with strict mode requiring all claims supported; (3) RAGAS (LLM-judged via OpenRouter) is post-response and offline, never in the latency path; (4) the two score families keep different names and are never reported as each other; (5) one bounded retry, then deterministic abstention.

---

## 18. Governance and Security-in-Build  `[M G13, G14]`
- **Audit chain:** every event hashed as `SHA-256(prev_hash + event_payload)`; append-only; verification CLI recomputes the chain `[M G13]`.
- **Tenant isolation:** `tenant_id` in every PostgreSQL query and every Redis key `[M G13]` (the Blueprint says "SQLite/Postgres"; PostgreSQL only per ADR-014); response echoes `tenant_id` (used by k6 leak check, FR-01). Aligns with project CLAUDE.md rule 1 (A-21).
- **No raw PII persisted** in logs, Postgres, Redis or traces; only redacted text and digests `[M G13]`.
- **Signed MCP manifests `[M G13]`:** Ed25519 over RFC 8785-canonicalized manifest content with SHA-256 artifact digests, public-key trust store, fail-closed verification at startup, documented rotation and revocation; see ADR-013 in §17.1.
- **Secrets:** `OPENROUTER_API_KEY` and database credentials come only from `.env` (git-ignored) or the process environment / a secret store; never committed, logged, echoed in errors, traced or shown in the workbench. Model IDs are configuration, not code (ADR-007).
- **Retrieved content is data, not instructions:** document text asking the agent to change rules or skip citations is ignored; enforced by the injection shield and Verification veto.
- **No SLA claims in answers:** engineering targets in this document are design targets, not commitments the assistant may state to end users (A-21).

---

## 19. Token Optimization  `[M G17]`
1. Atomic Obsidian notes in `knowledge_vault/` with YAML frontmatter `id`, `domain`, `risk_tier`, `version` and explicit `[[wikilinks]]`.
2. `graphify build ./src ./knowledge_vault --output graph.json` produces the structural graph; at runtime `mcp-graphify-vault` resolves the anchor node and traverses ≤ depth 2, injecting only the minimal subgraph (~320 tokens vs ~1,400 raw).
3. Target 45–65% prompt-token reduction; KPI-26 gate is ≥ 45% (A-28). The `graphify` CLI is an external tool whose availability and CLI shape must be verified before Milestone 5 (A-31).

---

## 20. Incident Response Runbook  `[M G10/G11]`
| Scenario | Alert trigger | Mitigation |
|---|---|---|
| Latency breach (> 600 ms) | p95 e2e > 550 ms for 30 s | enable aggressive semantic cache (cosine ≥ 0.92); drop BM25/dense `top_k` 50 → 25 |
| Hallucination surge | RAGAS faithfulness < 0.90 (5 min window) | raise cross-encoder cutoff 0.42 → 0.55; strict extractive-quote mode |
| MCP server hang | JSON-RPC timeout > 150 ms, > 1% rate | trip MCP bulkhead; failover to cached read-replica index; restart MCP worker |
| Cache stampede / leak | tenant key collision or Redis CPU > 85% | enforce `SHA256(tenant_id:user_id:norm_query)` prefix + jittered TTL (300 s ± 45 s) |
The aggressive-cache mode must stay inside one tenant namespace; it never shares entries across tenants.

---

## 21. Load Testing Plan  `[M G15/G16]`
- **k6** `load_tests/k6_50k_load.js`: stages 2 m → 10K, 3 m → 50K, 5 m at 50K, 2 m → 0. Thresholds from the Blueprint: `p(50)<250`, `p(95)<450`, `p(99)<600`, `http_req_failed rate<0.0005`, `checks rate>0.999`. (Blueprint script uses p50 < 250 while KPI-31 says ≤ 240; KPI-31 is the stricter and is used in the scorecard.) Payload `{tenant_id, user_id, query}`, header `X-Tenant-ID`, endpoint `POST /api/v1/agent/query`, per-response `tenant_id` leak check.
- **JMeter** `load_tests/jmeter_50k_plan.jmx`: 1 controller + 10 workers × 5,000 threads = 50,000 VUs, ramp 180 s, 600 s duration, non-GUI; duration assertion 600 ms; JSONPath assertion `$.faithfulness >= 0.92` (so the response body must expose `faithfulness`, FR-01 extension `[R]`); Constant Throughput Timer; Backend Listener (InfluxDB/Prometheus).
- **Hardware reality:** 50,000 VUs needs a distributed load generator and a scaled deployment. This development host (4 vCPU, 15 GB) cannot produce evidence for the 50K claims; Milestone results from it are labelled "smoke / reduced-scale" and make no KPI-31..36 claim (A-20, A-32).

---

## 22. Streamlit Developer Workbench  `[M G18]`
Six tabs in `app.py`:
1. Architecture & Workflow: contract checklist, `docs/workflow_orchestration.png`, triage console, ReAct trace, Tier 3 approve/reject queue.
2. 3-Stage Hybrid RAG Lab: BM25 / cosine / RRF / cross-encoder scores side by side; sliders `k1`, `b`, RRF `k`, `threshold`.
3. MCP & Plugin Inspector: server status, JSON-RPC payload inspector, plugin toggles.
4. Memory & Graphify Tokens: subgraph visualizer, Obsidian note viewer, session-state browser (PostgreSQL + Redis; the Blueprint says SQLite/Redis, see ADR-014), token-savings gauge.
5. Red Team & Circuit Breaker: one-click adversarial tests, breaker trip/reset.
6. 36-KPI Scorecard & 50K Load: span waterfall, RAGAS gauges, latency histogram, pass/fail scorecard.
Gate 12 says the KPI scorecard is in "Tab 5" while Gate 18 puts it in Tab 6 → **Tab 6** (A-23). The workbench never displays secrets or raw document text beyond what a developer explicitly opens, and shows tenant context.

---

## 23. Traceability Matrix  `[M]`
| Gate | Topic | Design section | Planned milestone |
|---|---|---|---|
| 0 | Stack, MCP servers, plugins | §3, §4, §6.1, §11 | M1 (foundation), M2, M3 |
| 1 | design.md (7 sections) | §1, §6, §3-§4, §13, §14, §16, §17 | this document |
| 2 | Workflow diagram | `docs/workflow_orchestration.png`, §10 | done (Gate 2 task) |
| 3 / 8 | 3-stage RAG, RAGAS | §5, §15 | M4, M9 |
| 4 | Harness, bounded loop | §6.4-6.6, §8 | M5 |
| 5 | Context, memory | §9 | M6 |
| 6 / 7 | Triage, subagents | §7 | M7 |
| 9 | Reliability patterns | §10 | M5, M7 |
| 10 / 11 | Observability, incidents | §12, §20 | M8 |
| 12 | 36 KPIs | §14 | M9 |
| 13 / 14 | Governance, red team | §18, §15 | M3, M9 |
| 15 / 16 | Scale, load tests | §21 | M10 |
| 17 | Obsidian + Graphify | §19 | M6 |
| 18 | Streamlit workbench | §22 | M11 |

---

## 24. Implementation Milestones  `[R]`
| # | Milestone | Scope |
|---|---|---|
| M1 | Project foundation | layout, env (Python 3.11 via uv), Pydantic Settings (reads `.env`), FastAPI, `/healthz` `/readyz`, OpenRouter client (key, model, base URL, timeout, retries from settings; mocked in tests), logging, error handling, pytest |
| M2 | Contracts and plugin registry | Pydantic contracts (§6), Pluggy registry, `mcp_config.json`, PII + injection plugins |
| M3 | State store and audit | Postgres/Redis, `mcp-state-store`, tenant-scoped keys, hash-chained audit |
| M4 | Hybrid RAG | chunking, BM25, FAISS, RRF, cross-encoder, `mcp-hybrid-rag` |
| M5 | Harness and loop | ToolExecutionHarness, breaker, state machine, HITL |
| M6 | Memory and Graphify | goal anchor, compression, windowing, vault |
| M7 | Triage and subagents | LangGraph graph, local triage classifier, Verification Subagent (§7.1) |
| M8 | Observability | OTel, Prometheus, Grafana |
| M9 | Evaluation | golden set, RAGAS, red team, KPI scorecard |
| M10 | Load testing | k6/JMeter, reduced-scale evidence |
| M11 | Workbench | Streamlit six tabs |
Each milestone ends with automated tests and a statement of what was and was not measured. No performance target is reported as achieved without a stored run artifact (`docs/results/`, with run ID and date).

---

## 25. Assumptions, Ambiguities and Open Decisions
| ID | Item | Resolution in this design |
|---|---|---|
| A-1 | Gate numbering (Gate 0 plus 1–18; merged headings) | all 19 covered (§0.3) |
| A-2 | FAISS index: Gate 0 says IVF-PQ, Gate 3 says HNSW | **Resolved:** HNSW first (ADR-011), configurable abstraction; IVF-PQ evaluated later |
| A-7 | BM25 and dense assumed parallel | measure; re-cut §13 if serial |
| A-13 | exactly 0.42: pass rule `> 0.42`, abstain rule `< 0.42` | treat as abstain |
| A-14 | pool 40 > batch 32; 8 ms max-wait inside 45 ms | verify under load |
| A-20 | LLM provider is OpenRouter, outside the 450 ms loop budget and not certifiable at 50K VUs | label results; stub/cached LLM for load tests; ADR-007, §13.5 |
| A-21 | Project CLAUDE.md describes a different product | adopt its two hard rules as compatible policy (§0.5) |
| A-23 | KPI scorecard in Tab 5 (Gate 12) vs Tab 6 (Gate 18) | Tab 6 |
| A-24 | "scale-normalized" fused scores | min-max to [0,1] for display |
| A-25 | triage "< 30 ms" (Gate 2) vs "≤ 25 ms" (Gates 6/7, KPI-05) | 25 ms |
| A-26 | abstention "< 90 ms" cannot be end-to-end given stage targets | measured from top-score availability to response |
| A-27 | span names differ between Gate 10 and KPI table | Gate 10 names; alias map in evaluator |
| A-28 | token reduction 45% / 55% / 45–65% | gate ≥ 45%; 55% stretch |
| A-29 | context recall: KPI-10 recall@50 ≥ 0.92 vs RAGAS gate ≥ 0.85 | enforce both as separate metrics |
| A-30 | reranker "sub-35 ms" (Gate 0) vs "< 45 ms" (Gate 3, KPI-09) | 45 ms |
| A-31 | `graphify` CLI availability and shape unverified | verify before M6 |
| A-32 | development host cannot reach 50K VUs | reduced-scale smoke only; no 50K claim |
| A-33 | signed-manifest scheme not specified | **Resolved:** Ed25519 over canonicalized manifest, SHA-256 digests, trust store and rotation (ADR-013, §17.1) |
| A-34 | HITL expiry timeout not specified | configurable, default chosen in M5 `[R]` |
| A-35 | Python 3.11 is mandated; dev host defaults to 3.14 | project `.venv` on 3.11 via uv (Milestone 1) |
| A-36 | authentication mechanism is not specified by the Blueprint | API credential → tenant mapping `[R]`, to be designed in M2/M3; tenant taken from the principal (ADR-012) |
| A-37 | prompts and retrieved chunks are sent to an external service (OpenRouter) | redact PII first (`[M G0]`); send minimum context; operations/legal to confirm this is acceptable for real tenant data; synthetic data only until then |
| A-38 | Gate 16 asserts `$.faithfulness >= 0.92`, per-request RAGAS needs an LLM judge | **Resolved:** response `faithfulness` = in-path `nli_support_ratio`; RAGAS post-response/offline (§7.1, ADR-015); assertion applies to `ANSWERED` only |
| A-39 | per-tenant shard memory/capacity at 50 tenants is unmeasured | lazy-load + LRU cap; measure in M4 |
| A-40 | the user-preferred stack (Sentence Transformers, Cross-Encoder) vs Blueprint ONNX Runtime | use Sentence Transformers models with the ONNX backend/export so both hold; confirm latency in M4 |
| A-41 | `OPENROUTER_API_KEY` may already be exported in the shell and would override `.env` (Pydantic Settings precedence) | document the precedence; expose `key_source` label; tell developers to unset the shell variable if the `.env` value is intended |
| A-42 | Verification Subagent NLI model unspecified | **Resolved:** local NLI cross-encoder + local bi-encoder in-path; LLM judge (OpenRouter) only for RAGAS; model identity chosen by benchmark (A-43) |

| A-43 | NLI model choice, `τ_ent`/`τ_con`, and the in-path relevance calibration are unmeasured | choose and calibrate on the labeled set before M7; record model hashes; thresholds that make the gate looser than the Blueprint values are not allowed |
| A-44 | RAGAS sampling rate and judge cost/rate limits at traffic scale | sample; judge via OpenRouter; missing score ≠ pass; decide rate in M9 |
| A-45 | role of `pgvector` (Gate 0 lists it) when retrieval uses FAISS | extension available, not on the retrieval path; revisit in M3 |
| A-46 | no p50 per-stage split; completion allowance assumes bounded `max_tokens` | add p50 split and the `max_tokens` cap when the LLM is benchmarked |

Resolved in v0.3 and v0.4: ADR-010 (local triage classifier), ADR-012 (per-tenant shards), A-2/ADR-011 (HNSW), A-33/ADR-013 (Ed25519 manifests), I-1 (p99 allocation), I-5/ADR-014 (PostgreSQL only), A-38/A-42/ADR-015 (verification). Still open for the reviewer: see §27.

---

---

## 26. Review and Lock Checklist
- [x] §0–§5 reviewed (requirements unchanged since v0.1; wording corrections listed in the status line).
- [x] §6 contracts, error codes, tiers, JSON-RPC example and endpoint contract accepted.
- [x] §7.1 Verification Subagent specification accepted (NLI in-path; RAGAS post-response/offline; Blueprint thresholds preserved).
- [x] §13 allocations (p95 **and** p99, grouped local / retrieval / verification / external) accepted as proposals; §13.6 shows nothing as achieved.
- [x] §14 matrix has exactly 36 KPIs with Blueprint thresholds (verified programmatically against the docx).
- [x] §16 has 12 FMEA rows; §17 has ADRs for retrieval weights, ONNX quantization, Redis key isolation and the bounded loop.
- [x] ADR-007, 010, 011, 012, 013, 014, 015 (§17.1) accepted.
- [x] Deviations D-1 to D-6 in §27.5 accepted by the reviewer (2026-11-18); D-7 (diagram labels) resolved.
- [x] Open items O-1 to O-8 in §27.5 explicitly deferred to the milestones named there (none blocks Milestone 1 except O-8, handled inside Milestone 1).
- [x] Status changed from DRAFT to **LOCKED** (v1.0, 2026-11-18) on the reviewer's explicit approval; all checks in §27.7 passed.

---

## 27. Final Review against the Blueprint (v1.0)

### 27.1 Method
(a) Automated checks over this file: every `§n`, `§n.m`, `A-n` and `ADR-n` reference resolves; all 36 KPI thresholds equal the docx text (0 mismatches); the FMEA has 12 rows; §13.1 sums are 187/262 ms (local) and 450/590 ms (total); spec keyword coverage per gate (hyperparameters, names, thresholds, spans, file names). (b) Manual clause-by-clause reading of Gates 0–18. (c) The Gate 2 diagram was cross-checked label by label from `scripts/workflow_orchestration.dot` (59 labelled nodes). "Present" means documented in this file, not implemented, not measured.

### 27.2 Gate-by-gate verification
| Gate | Blueprint requirement (summary) | Where | Result |
|---|---|---|---|
| 0 | Stack, MCP servers (`hybrid-rag`, `state-store`, `graphify-vault`), plugins, `mcp_config.json` values | §3, §4, §6.1, §11, ADR-006/008 | Present; D-1 (LLM runtime), D-3 (index); `mcp_config.json` file itself not yet created (O-3) |
| 1 | `design.md` with 1.1–1.7 | §1, §6, §3–§4, §13, §14, §16, §17 | Present; D-2 (proof wording) |
| 2 | Workflow image, 300 DPI, four layers, failure paths; render in Tab 1 | diagram, §22 | Present; D-7 resolved |
| 3 / 8 | 3-stage RAG parameters, 250-question RAGAS set, release gates | §5, §14, §15, §7.1 | Present |
| 4 | Harness (Pydantic, repair, RBAC tiers, UUIDv4), bounded loop limits | §6.4–6.6, §8 | Present |
| 5 | GoalAnchorBlock, compression ≤ 180, 3-turn window, `session_facts` | §9, ADR-014 | Present |
| 6 / 7 | Triage routes and tags; three subagents and guardrails | §7, §7.1, ADR-010, ADR-015 | Present |
| 9 | Circuit breaker, bulkheads, abstention < 90 ms, async HITL | §10, §13.4 | Present; D-6 |
| 10 / 11 | traceparent, 10 spans, 4 incident runbooks | §12, §20 | Present; troubleshooting guide not written (O-6) |
| 12 | 36 KPIs in CI/CD and scorecard | §14, §22 | Present; D-5; CI/CD pipeline not designed (O-4) |
| 13 / 14 | Hash-chained audit, tenant isolation, no raw PII, signed manifests; 100-prompt red team (5 categories) | §18, §15, ADR-009/012/013 | Present (plan only) |
| 15 / 16 | k6 + JMeter plans, scale architecture, 50K VUs | §21, §3, §13 | Present; D-1, D-2; no 50K evidence possible on this host |
| 17 | Obsidian atomic notes, Graphify, depth ≤ 2, ~320 vs ~1,400 tokens | §9, §19 | Present; `graphify` CLI unverified (A-31) |
| 18 | Six-tab Streamlit workbench | §22 | Present; D-5 |

### 27.3 Cross-reference, ADR, FMEA and KPI checks
- **References:** all `§`, `§n.m`, `A-` and `ADR-` references resolve (the only forward reference, §27, now exists).
- **KPIs:** 36 of 36 rows match the Blueprint threshold text.
- **FMEA:** 12 rows, covering Redis down, reranker timeout, MCP crash/hang, LLM 429/5xx, plus PostgreSQL, indexes, injection, PII, cache, loop, HITL and OTel. The verifier fail-closed rule is recorded under the table.
- **ADRs 001–015 consistent with each other:** ADR-007 (OpenRouter, external) ↔ §13.7, §3.1/§3.3, §17.1; ADR-010 (local triage, no OpenRouter) ↔ §7, §13.1 (group A); ADR-011/012 (HNSW, per-tenant shards) ↔ §5.4, §17.1; ADR-013 (Ed25519) ↔ §18; ADR-014 (PostgreSQL only) ↔ §3.3, §9, §18, §22; ADR-015 (verification) ↔ §7.1, §6.8, §12, §13.1 (group C).
- **Environment variables:** `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, `OPENROUTER_BASE_URL` are documented in §3.3, ADR-007 (§17.1) and §18; no key value or model ID appears anywhere in the file; `.env` is in `.gitignore`.
- **Target vs measured:** §13.6 lists every figure as NOT MEASURED; 200–600 ms, 50,000 VUs, p50/p95/p99 and all per-stage numbers are targets or allocations.

### 27.4 Gate 2 diagram references
Verified consistent with the design: four layers; harness chain and tiers; three RAG stages with 50/50/40/4 counts and 12/25/3/45 ms; failure paths F1–F4 including bounded retry max 1; ReAct limits 5/120/450 ms; HITL `PENDING_APPROVAL` in Postgres; PostgreSQL + Redis; observability chain; end-to-end 200–600 ms with p50/p95/p99 240/450/590; external LLM labelled "(external)".
One mismatch was found and is now **resolved**: the verification nodes read "RAGAS ≥ 0.92 / ≥ 0.90" inside the in-path flow, and the LLM node did not name its provider. With the reviewer's approval (D-7) the generator script was updated and `docs/workflow_orchestration.png` regenerated: the nodes now read "Faithfulness Evaluation: NLI support ≥ 0.92" and "Answer Relevance Eval.: Relevance ≥ 0.90", the LLM node reads "OpenRouter (external provider)", and the Post-Execution RAGAS node keeps "faithfulness ≥ 0.92" (post-response). The diagram now matches §7.1. The backup `architecture_diagram.png` was not touched.

### 27.5 Unresolved deviations and open items
Deviations from the literal Blueprint (all documented, none hidden):
| ID | Deviation | Status |
|---|---|---|
| D-1 | LLM served by OpenRouter, not self-hosted vLLM/TensorRT-LLM with continuous batching and prefix caching (Gates 0, 15, 16). TTFT, cost and the 50K-VU latency KPIs (KPI-25, 29, 31–35) cannot be certified against OpenRouter | **Accepted 2026-11-18** (ADR-007). Conformance: the Blueprint names the provider only as a stack choice; all functional gates are kept. Simplicity: one provider behind a thin interface, no GPU serving stack |
| D-2 | Gate 1.4 says "proving" p95/p99; this document gives p95 and p99 allocations only. Proof requires measured runs, and this host cannot generate 50,000 VUs | **Accepted 2026-11-18.** Conformance: the budget structure the gate requires is present; measurement is the only thing deferred, to M10 |
| D-3 | HNSW used where Gate 0 lists FAISS-IVF-PQ (Gate 3 specifies HNSW) | **Accepted 2026-11-18** (ADR-011). Conformance: Gate 3 hyperparameters (`efSearch = 64`) are HNSW. Simplicity: one index type, one small `VectorIndex` interface |
| D-4 | PostgreSQL only; Blueprint mentions SQLite in Gates 13, 16, 18 | **Accepted 2026-11-18** (ADR-014). Conformance: tenant isolation, audit chain and session facts requirements are met by PostgreSQL. Simplicity: one durable store instead of two |
| D-5 | KPI scorecard in Tab 6 (Gate 18) vs "Tab 5" (Gate 12) | **Accepted 2026-11-18** (A-23). Conformance: Gate 18 is the detailed tab specification |
| D-6 | "< 90 ms" abstention measured from top-score availability, not end-to-end (stage targets alone sum to 118 ms) | **Accepted 2026-11-18** (A-26). Conformance: the only reading consistent with the Blueprint's own stage targets; the definition is shown in every KPI report |
| D-7 | Gate 2 diagram labels implied RAGAS in the in-path verification flow and did not name OpenRouter | **Resolved (approved by reviewer):** nodes relabelled to NLI support ≥ 0.92 / Relevance ≥ 0.90, LLM node names OpenRouter, PNG regenerated |
Stricter-value interpretations (not deviations): triage 25 ms (vs "< 30 ms" in Gate 2), reranker 45 ms (vs "sub-35 ms" in Gate 0), p99 590 ms (vs 600), token reduction ≥ 45% (vs 55% / 45–65%), p50 240 ms (vs k6 script 250).

Open items (work not yet done, not conflicts):
| ID | Item | Needed before |
|---|---|---|
| O-1 | Full JSON Schema per MCP tool, generated from the Pydantic models | M2 |
| O-2 | Authentication / credential→tenant mapping (A-36) | M2–M3, before any multi-tenant claim |
| O-3 | `mcp_config.json` file created from the Blueprint values | M2 |
| O-4 | CI/CD pipeline for continuous KPI measurement | M9 |
| O-5 | Operations/legal sign-off for sending tenant content to OpenRouter (A-37); synthetic data only until then | any real-data use |
| O-6 | Troubleshooting guide (Gate 11 title) beyond the four-scenario runbook | M8 |
| O-7 | Benchmarks: triage accuracy vs 25 ms (A-43/I-14), NLI thresholds (A-43), shard capacity (A-39), RAGAS sampling (A-44) | M4, M7, M9 |
| O-8 | `OPENROUTER_API_KEY` already exported in the shell would override `.env` (A-41); `python3.11` wheels for torch/faiss/onnx unverified (A-35) | M1 |

### 27.6 Gate 1 compliance checklist
| Gate 1 requirement `[M]` | Section | Status |
|---|---|---|
| `design.md` in repository root | repo root | Present |
| 1.1 Charter, scope, non-goals (no autonomous clinical/financial/legal execution without HITL), personas | §1, §10 | Present |
| 1.2 MCP tool and data contracts, Pydantic v2 models, regex constraints, error codes | §6 | Present; full per-tool JSON Schemas pending (O-1) |
| 1.3 Topology and data flow (API Gateway, Redis, MCP servers, ONNX reranker, Postgres) | §3, §4, diagram | Present (wording corrected in v0.4) |
| 1.4 Latency budget, p95 ≤ 450 / p99 ≤ 600 ms: per-stage p95 and p99, local vs external separated | §13 | Present as **allocation and targets**; proof not claimed (D-2) |
| 1.5 KPI and SLA gate matrix, 36 KPIs | §14 | Present; thresholds verified |
| 1.6 FMEA, 12 rows | §16 | Present |
| 1.7 ADRs: hybrid weights, ONNX quantization, Redis key isolation, bounded ReAct | §17 (ADR-001..004) | Present |
| Gate 2 workflow image | `docs/workflow_orchestration.png` | Present; labels corrected (D-7 resolved), regenerated and visually inspected |
| Review and lock | §26, §27.7 | **LOCKED v1.0 (2026-11-18)** |

### 27.7 Lock record (2026-11-18)
| Check | Result |
|---|---|
| Sections §0–§27 present and contiguous; all `§n`, `§n.m`, `A-`, `ADR-`, `D-`, `O-` references resolve | Pass |
| 36 KPI thresholds equal the Blueprint text | Pass (36/36) |
| FMEA rows | Pass (12) |
| ADRs 001–015 present and mutually consistent; ADR-001..004 cover the four Gate 1.7 topics | Pass |
| §13.1 sums: local 187 / 262 ms, total 450 / 590 ms | Pass |
| Diagram: 59 labelled nodes parsed; required labels and figures present; every diagram concept appears in this document; RAGAS only in the post-execution node; LLM node names OpenRouter | Pass |
| Final PNG opened and visually inspected (full view and zoomed regions): four layers, harness frame, F1–F4, three RAG stages, verification flow, memory, observability, legend; no overlapping nodes; harness boundary label readable | Pass |
| PNG valid, 8700 × 5940 px, 300 DPI metadata, landscape | Pass |
| Backup `architecture_diagram.png` unchanged (SHA-256 `eba501af…962477`) | Pass |
| Final PNG SHA-256 | `48868d2bd6bebb0a898d9d50a915e4e8d0ad2533f4fd9cbf1484d55e40579882` |
| Performance wording: every latency, throughput, concurrency, accuracy and cost figure is a target `[M]` or an allocation `[R]`; §13.6 records all as NOT MEASURED; nothing says 50,000 VUs, 200–600 ms or any KPI was achieved | Pass |
| No API key, key prefix or model ID in this document; `.env` is git-ignored | Pass |
Known limits of this review: it checks documentation consistency only. Nothing has been implemented, run under load, or measured; the open items O-1 to O-8 remain.

