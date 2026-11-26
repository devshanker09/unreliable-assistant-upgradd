# The Unreliable Assistant

Enterprise-grade agentic RAG service. The architecture is fixed by the locked
[design.md](design.md) (Gate 1, v1.0) and shown in
[docs/workflow_orchestration.png](docs/workflow_orchestration.png) (Gate 2).

**Status: Milestones 1 to 11 are implemented as code, with large parts unverified or unmeasured.**
Read each milestone's "Known limitations". In short: no performance target (design.md §13.6) has been
measured at the required scale; the Docker-dependent pieces (PostgreSQL integration tests, observability
stack, the full chain through the real MCP servers) were not run where this was written; there is no
authentication (A-36); the Verification Subagent's relevance gate abstains on nearly every answer until
it is calibrated (Milestone 7); and the `mcp-graphify-vault` manifest is unsigned so that server does not
start until a key holder signs it.

## Setup (Python 3.11, uv)

```bash
uv python install 3.11
uv sync                      # creates .venv from pyproject.toml / uv.lock
cp .env.example .env         # then edit; .env is git-ignored, never commit it
```

`.env` variables (see `.env.example`): `OPENROUTER_API_KEY`, `OPENROUTER_MODEL` (no default),
`OPENROUTER_BASE_URL` (default `https://openrouter.ai/api/v1`), `OPENROUTER_TIMEOUT_S`,
`OPENROUTER_MAX_RETRIES`, `LOG_LEVEL`, `LOG_JSON`, `ENV`.
Precedence (locked design, ADR-007): variables exported in the shell **override** `.env`. If your
shell already exports `OPENROUTER_API_KEY`, the `.env` value is ignored; run
`unset OPENROUTER_API_KEY` to use it. The app logs a warning (names only, never values) when both
are set with different values, and when `.env` is readable by other users (`chmod 600 .env`).
Blank values and the placeholder text from `.env.example` count as unset. `/readyz` shows
`openrouter_key_source` (`init`, `env`, `dotenv` or `unset`), never the key.

## Run

```bash
uv run uvicorn --factory api.main:create_app --port 8000
curl localhost:8000/healthz     # liveness: always 200
curl localhost:8000/readyz      # readiness: 200 when the OpenRouter key and model are configured, else 503
```

`/readyz` reports configuration only. It never calls OpenRouter.

## Test

```bash
uv run pytest            # unit tests; OpenRouter is mocked, no key or network needed
uv run ruff check .
RUN_LIVE=1 uv run pytest -m live   # optional: one real OpenRouter call (spends a few tokens)
```

## Milestone 2: contracts and guardrail plugins

- `contracts/` holds the strict Pydantic v2 models of design.md §6. Generated JSON Schemas live in
  `contracts/schemas/` (`python -m contracts.schemas`; `--check` fails if they are stale).
- `mcp_config.json` carries the Blueprint's Gate 0 values verbatim and is validated by
  `contracts/mcp_config.py`.
- `plugins/` is the Pluggy registry: `pii_redactor` (priority 10) then `injection_shield`
  (priority 20), both fail-closed. `/readyz` reports `plugins: fail` if a fail-closed guardrail is
  not active. The other plugins named in the config (circuit breaker, RAGAS auditor, OTel
  exporter, HITL) are declared but not implemented until later milestones.
- The detectors are pattern based. KPI-02 (PII recall), KPI-03 (injection block rate), KPI-06
  (false refusals) and KPI-01 (pre-hook latency) are **targets and have not been measured**; M9
  measures them on the red-team suite. Known misses and false positives are listed as strict
  xfail tests in `tests/unit/test_known_limitations.py`.
- The registry refuses to start without the mandatory guardrails: `pii_redactor` (10) and
  `injection_shield` (20) must be declared as fail-closed `PRE_EXECUTION` plugins, PII first
  (FR-02). A config that omits or weakens them leaves the service not ready (`/readyz` 503).
- **Tenant isolation is NOT implemented yet** (design ADR-012: authenticated tenant, per-tenant
  index shards, namespaced caches; Milestones 3 and 4). In Milestone 2 `tenant_id` is only format
  validated, carried in audit events, and used by one heuristic (the shield flags references to
  other tenant ids). Do not rely on this code for tenant separation.

## Layout (design.md §4.1)

`api/` FastAPI app, settings, logging, errors, OpenRouter client · `contracts/` Pydantic contracts and
JSON Schemas · `plugins/` Pluggy registry and guardrails · `mcp_config.json` ·
`tests/` · `scripts/generate_workflow.py` regenerates the Gate 2 diagram (needs `graphviz` and
`pillow`, which are not application dependencies).

## External dependency

OpenRouter is an external inference dependency: its latency, rate limits and availability are not
controlled by this system (design.md §13.7).

## Milestone 3: state store and audit

PostgreSQL 16 + pgvector and Redis run under Docker Compose (persistent volumes, health checks,
ports published on `127.0.0.1` only). Docker is used through scoped sudo, not the `docker` group:

```bash
# generate the POSTGRES_* / REDIS_* secrets and the three URLs in .env (see .env.example)
sudo docker compose up -d --wait
uv run alembic upgrade head                 # migrations run as the schema owner (DATABASE_ADMIN_URL)
uv run alembic downgrade base               # rollback (drops the tables and their rows)
uv run python -m state.verify_cli --all     # recompute every audit chain; exit 1 on tampering
uv run python -m mcp_servers.state_store.server   # mcp-state-store, Streamable HTTP on 127.0.0.1:8081
uv run pytest tests/integration             # needs the stack; skipped (not failed) when it is down
```

- **Isolation, twice.** Every query filters on `tenant_id`, and row-level security (ENABLE + FORCE)
  restricts the least-privilege `ua_app` role to the tenant bound to the transaction
  (`set_config('app.tenant_id', ..., true)`). An unbound transaction sees nothing. Redis keys are
  `t:{tenant}:...`.
- **Audit.** One SHA-256 chain per tenant plus the reserved `_system` chain for operator events;
  `hash = SHA-256(prev_hash + RFC 8785 canonical event)`. Append-only (triggers block
  UPDATE/DELETE/TRUNCATE; the app role has no such grants). Payloads are an allow-list per event
  type: unknown types, unknown fields or non-conforming values are rejected, not dropped.
- **Session facts.** Writes with detectable PII or credentials are rejected (pattern based; see the
  M2 known limitations, which apply equally here).
- **Signed manifest.** `manifests/state-store.manifest.json` is Ed25519-signed (ADR-013) and
  verified fail-closed at server start. The dev private key lives outside the repo
  (`~/.local/share/unreliable-assistant/signing/`); `dev` keys are rejected when `ENV=prod`.
  Editing any listed artifact requires re-signing: `python -m mcp_servers.state_store.manifest sign ...`.
- **Not measured.** `pool_size = 200` and every latency/throughput figure in design.md are
  configuration targets; nothing was benchmarked in M3. The tests prove correctness, not performance.
- **Known gaps.** The state-store server has no caller authentication (design O-2; trusts the
  harness-supplied `tenant_id`, binds to localhost). The idempotency ledger, shard registry and
  credential-to-tenant mapping tables named in ADR-014 are not part of M3.

## Milestone 4: three-stage hybrid retrieval and `mcp-hybrid-rag`

```bash
uv sync --group export                         # one-time: CPU torch + optimum for the ONNX export
uv run python -m retrieval.model_fetch fetch   # pinned revisions, safetensors/ONNX only (3.4 GB)
uv run python -m retrieval.export_onnx         # reranker -> ONNX; FP16 for both (digests -> models.lock.json)
uv run python -m retrieval.model_fetch verify  # fail-closed integrity check against models.lock.json
uv run alembic upgrade head                    # migration 0002: shard_registry
uv run python mcp_servers/rag_server.py        # stdio server (what mcp_config.json launches)
uv run python -m eval.bench_retrieval --reps 1 --precision fp32   # writes docs/results/m4_smoke_*.json
```

- **Pipeline** (`retrieval/`): BM25Okapi over an inverted index (k1 1.25, b 0.75, top 50, JSON not
  pickle; the rank-bm25 package is only a test oracle) in parallel with bge-large-en-v1.5 + FAISS
  HNSW (M 32, efConstruction 200, efSearch 64, top 50) -> RRF (k 60, dedup by chunk hash, pool 40)
  -> bge-reranker-v2-m3 in micro-batches of 32 (a 40 pool runs as 32 + 8). Chunks are returned only
  above 0.42; if none are, `abstain` is true, no chunk text leaves the server, and
  `retrieval/abstain.py` supplies the fixed template and its `emit_ms` (A-26 definition).
- **Isolation** (ADR-012, scope D1): per-tenant shards `indexes/{tenant_id}/`, found through a
  Postgres `shard_registry` that the server can only read, under row-level security. Unknown
  tenant -> `E_RBAC`. A shard loads only if its manifest digest equals the registry's and every file
  digest matches. The tenant id is **trusted from the harness**: this is *not* authenticated
  multi-tenant isolation until the credential-to-tenant mapping (design O-2) exists.
- **Ingest** (`retrieval/ingest.py`, schema-owner credentials): documents with detected PII,
  credentials or injection patterns are quarantined (only ids and rule labels are reported).
- **Signed manifests**: M3's verifier is now a shared core (`mcp_servers/manifest_core.py`);
  `hybrid-rag` has its own signed manifest covering the retrieval code and `models.lock.json`.
  Editing any listed file needs a re-sign (`python -m mcp_servers.rag_manifest sign ...`).
- **Corpus**: `corpus/` is synthetic (3 fictional tenants, unique canary strings), regenerated by
  `python corpus/generate.py`.

### Measured on this host (4 vCPU Xeon, no GPU, ONNX Runtime CPU) and NOT met

Artifacts: `docs/results/m4_smoke_20261118T071957Z-1bb038.json` (FP32) and
`docs/results/m4_smoke_20261118T074651Z-5fa866.json` (FP16). 18 queries, 1 repetition, 3 synthetic
tenants. Reduced-scale smoke; p95 over 18 samples is a coarse estimate.

| Stage | Design budget (p95) | FP32 measured p50 / p95 | FP16 measured p50 / p95 | Status |
|---|---|---|---|---|
| BM25 (KPI-07) | 12 ms | 0.19 / 1.13 ms | 0.17 / 0.32 ms | met on this tiny corpus |
| Dense incl. query embedding (KPI-08) | 25 ms | 244 / 1,699 ms | 258 / 361 ms | **MISSED** |
| RRF | 3 ms | 0.11 / 0.68 ms | 0.12 / 0.15 ms | met |
| Cross-encoder rerank of 40 (KPI-09) | 45 ms | 30,955 / 44,860 ms | 35,927 / 47,195 ms | **MISSED (about 1,000x)** |
| End to end retrieval vs `timeout_ms = 150` | 150 ms | 31,245 / 46,590 ms | 36,258 / 47,439 ms | **MISSED** |

- FP16 is slower than FP32 on the CPU execution provider; the design's FP16 choice (ADR-002)
  presumes accelerator hardware that this host does not have. No threshold was changed.
- The BM25 and RRF figures come from a corpus of a few dozen chunks per tenant. They say nothing
  about p95 at realistic shard sizes.
- Smoke relevance on the tiny synthetic set (MRR@4 1.0, nDCG@4 1.0, 6/6 out-of-scope queries
  abstained, 0/18 in-scope abstained) is **not** KPI-10..13 evidence; those need the 250-question
  golden set (M9). KPI-04 to KPI-13 and the 90 ms abstention figure remain NOT MEASURED against
  their gates.
- **Development-only override:** `RAG_TIMEOUT_MS` (default 150) must be raised to run the real
  models on this host. The real-model tests use 60000 and say so; the in-process server tests use
  a larger value only for the concurrency test. It is never a production setting.

### Known limitations (Milestone 4)

- Tenant id is harness-trusted (D1); no credential-to-tenant mapping; the state-store server is
  also unauthenticated (M3 gap). The registry is read-only to the server but the check is only as
  strong as the caller's tenant id.
- Cross-request dynamic micro-batching (`max_wait = 8 ms`, design §5.6) is **not** implemented:
  each request batches its own 40 pool. A `shared` public shard is not implemented. The semantic
  cache probe (ADR-012 test list) waits for the cache milestone.
- Chunks are 512 tokens **including** the two special tokens (510 content tokens, overlap 64),
  so no chunk is silently truncated by the model. Clarification, not a design change.
- The resource template `rag://chunks/{id}` has no tenant slot, so the tenant is a query parameter:
  `rag://chunks/<hash>?tenant_id=<tenant>` (clarification A-47).
- A request that exceeds the deadline frees the caller but its worker thread runs to completion.
- Pattern-based PII/injection scanning at ingest inherits the M2 known misses.
- Startup hashes only the model files it loads (a few GB); that adds seconds to server start.

## Milestone 5: tool harness, circuit breaker, bounded loop, HITL

- **`harness/executor.py`**: `ToolExecutionHarness`, the single choke point (design §8.1): strict
  validation -> deterministic repair (`harness/repair.py`, only the §6.5 rules, re-validate once) ->
  RBAC (`harness/rbac.py`, deny by default; the tier comes from the harness's tool registry, never
  from the caller) -> tenant check (`call.tenant_id` must equal the argument's `tenant_id`) ->
  UUIDv4 idempotency (`harness/idempotency.py`, tenant-scoped) -> circuit breaker -> Tier 3 HITL ->
  dispatch with the per-step timeout.
- **`plugins/circuit_breaker.py`**: registered from `mcp_config.json` (`max_identical_calls: 2`),
  trips on the same `(tool, canonical args hash)` failing twice, a timeout counts as a failure. The
  tenant is part of the key (stricter than §10.1) and the idempotency key is excluded from the hash.
  The recovery cooldown (30 s) is a `[R]` choice; the design fixes only the trip count.
- **`harness/hitl.py`**: Tier 3 writes `PENDING_APPROVAL` (hash of the arguments only) and does not
  execute. The call resumes only when it is re-submitted with an `APPROVED` `approval_id` for the
  same tenant, tool and argument hash. Expiry default 900 s (A-34, `[R]`). Without an approval
  service a Tier 3 call can never run.
- **`harness/loop.py`**: `INIT -> TRIAGE -> REASONING -> TOOL_CALL -> OBSERVATION -> VERIFY ->
  DONE | HALTED`; 5 iterations, 120 ms per step, 450 ms total (tool time only, LLM time excluded,
  §8.2), no repeated identical call without a mutation, one bounded regenerate after a veto, and
  deterministic abstention when retrieval says `abstain`.
- Tests: `tests/unit/test_harness.py`, `tests/unit/test_agent_loop.py` (unit tests with fakes).

### Known limitations (Milestone 5)
- Nothing here was exercised against the real MCP servers, PostgreSQL or Redis: the harness talks to a
  `ToolBackend` protocol and the loop to `Reasoner`/`Verifier` protocols that M7 implements. The
  triage state is a pass-through until M7.
- The idempotency store and breaker are in-process; with several API workers they are per worker.
- HITL is a harness component, not a `mcp_config.json` plugin (that file is verbatim from the
  Blueprint). The approve/reject API endpoint and the separation of requester and approver are not
  built. Observation compression (<= 180 tokens) is M6.
- No latency was measured.

## Milestone 6: memory, vault and `mcp-graphify-vault`

- **`memory/`**: `GoalAnchorBlock` (frozen, index 0 of the prompt: intent, normalized `SKU-`/`LOT-` ids,
  the project policy rules), extractive observation compressor (<= 180 tokens by a piece counter that
  is an estimate, not a model tokenizer; drops scores, hashes and stage timings, keeps the citation
  id), sliding window of the last 3 turns (RAM, or Redis under `t:{tenant}:window:{session}` with a TTL).
- **`vault/`, `knowledge_vault/<tenant>/`**: atomic notes (frontmatter `id`, `domain`, `risk_tier`,
  `version`, `[[wikilinks]]`) generated from the synthetic corpus (`python -m vault.build`), a native
  structural graph (`graph.json`) and a depth <= 2 subgraph. One graph per tenant directory, so a
  traversal cannot cross tenants. The external `graphify` CLI (design A-31) was **not** used or
  verified; this is an equivalent native implementation.
- **`mcp_servers/graphify_server.py`**: tool `graphify_subgraph`, resource `vault://notes/{id}?tenant_id=`.
  Its manifest (`mcp_servers/graphify_manifest.py`) exists but **`manifests/graphify-vault.manifest.json`
  is not signed**: signing needs the project signing key, which this work did not have, so the server
  refuses to start (fail-closed) until a key holder runs `python -m mcp_servers.graphify_manifest sign`.
- Measured on the synthetic vault (not the Blueprint's "~320 vs ~1,400" claim): the depth-2 subgraph of
  `acme-demo.provisioning.steps` is 8 notes / 640 estimated tokens against 2,582 for all 21 notes.
- Not done: the Retrieval Subagent does not call Graphify yet (the subgraph returns ids and
  edges only, so injecting it would add no text), and no real token-reduction KPI (KPI-26) was measured.

## Milestone 7: triage, subagents, verification, LangGraph, endpoint

- **`agent/triage.py`**: deterministic local classifier (intent, domain, risk tier, complexity ->
  `DIRECT_ANSWER | HYBRID_RAG | TRANSACTION_EXEC | REJECT_OOS`). It is rule-based, not "distilled"
  (no labelled set exists, A-43/O-7); accuracy is **NOT MEASURED**. Scope follows CLAUDE.md:
  provisioning, subscription tiers, maintenance windows; everything else is `REJECT_OOS` (so the
  corpus's backup / onboarding / runbook topics are out of scope by default; `in_scope` is configurable).
- **`agent/verifier.py`**: in-path Verification Subagent (design §7.1). Claims = sentences; each is
  checked with a local NLI cross-encoder (`cross-encoder/nli-MiniLM2-L6-H768`, Apache-2.0, pinned
  revision, digests in `nli.lock.json`, deliberately **outside** `models.lock.json` because that file is
  covered by the signed hybrid-rag manifest). Approve only if no claim is contradicted, support ratio
  >= 0.92 and relevance >= 0.90; strict mode needs every claim supported; any error, timeout or
  missing model is a veto. Thresholds cannot be configured looser than the Blueprint values.
  Premises are the cited chunk **and its sentences**: measured on the real model, a claim that one
  sentence states scores ~0.99 entailment against that sentence but ~0.77 against the whole chunk.
  Uncited claims count as unsupported (design steps 2 and 3 disagree; this is the stricter reading).
- **`agent/reasoner.py`** (Retrieval Subagent: retrieve the query, then ask the external LLM to answer
  from <= 180 tokens of fenced documentation, strict extractive prompt after a veto), **`agent/execution.py`**
  (no transactional tool or planner ships, so transactions are `REJECTED`), **`agent/mcp_client.py`**
  (MCP host client behind the harness), **`agent/graph.py`** (LangGraph routing), **`agent/service.py`**
  and **`POST /api/v1/agent/query`** (`api/routes/agent.py`; `AGENT_ENABLED=true` connects the MCP servers).
- **Important findings (not hidden):**
  1. **The relevance gate abstains on nearly every answer.** Raw query/answer cosine of the local
     bi-encoder for correct on-topic answers measured 0.62 to 0.75 against the Blueprint's 0.90 (a
     RAGAS-scale number). The threshold was not loosened (A-43 forbids it). Until a calibrated mapping
     exists (needs the golden set and a RAGAS judge), the running system will mostly return the
     abstention template. `tests/models/test_real_nli.py` records this.
  2. On this CPU the bi-encoder relevance step took ~350-500 ms and NLI ~90 ms for three pairs, against
     a 60 ms verification allocation; with the default 250 ms fail-closed ceiling the real verifier can
     also time out here (observations, not KPI results).
  3. **Authentication does not exist** (A-36/O-2): `X-Tenant-ID` must equal the body tenant but anyone
     reaching the endpoint can pick a tenant. Do not expose it beyond a trusted network.
  4. `faithfulness` on a fixed capability message (the `hello` route) is reported as 1.0 to satisfy the
     contract for `ANSWERED`; it contains no factual claims.
  5. No semantic cache (C3) exists; the `cache.lookup` span is therefore never emitted.
- Not run here: the full chain against the real MCP servers, PostgreSQL and OpenRouter (no Docker
  access, no key use). Unit tests use fakes; the real NLI and bi-encoder models are exercised in
  `tests/models/`.

## Milestone 8: observability

- **`observability/`**: spans with the Gate 10 names (`hook.pre`, `triage.classify`, `agent.react.step`,
  `llm.generate`, `mcp.rag.*`, `hook.post.ragas`; extra `verify.nli`, `verify.relevance`,
  `harness.validate`, `agent.request`), W3C `traceparent` continuation, an attribute allow-list (ids,
  numbers, short enums only: no text, prompts or long strings), and OTel metrics.
- **Plugins** `otel_exporter` (installs the providers, OTLP/gRPC to the configured endpoint, never blocks
  a request) and `ragas_auditor` (post-response sampling; a missing or failing judge is recorded as
  MISSING, never as a pass). `UA_TELEMETRY_EXPORT=off` records spans in-process without exporting
  (the test suite sets it).
- **`infra/`** + the `observability` Compose profile: collector, Tempo, Prometheus (with the three
  runbook alert rules of design §20), Grafana (datasources and one overview dashboard).
- **Limits:** the four `mcp.rag.*` spans are *reconstructed* from the server-reported `stage_ms`
  (the signed RAG server is unchanged); `traceparent` is not forwarded into MCP server processes;
  `cache.lookup` is absent (no cache). **None of the infra files was run** (no Docker access): image
  tags, the exported metric names (`_milliseconds` suffix) and the dashboard are unverified. No RAGAS
  run has happened, so the hallucination alert has no real data source yet.

## Milestone 10: load testing assets (reduced scale only)

- `load_tests/k6_50k_load.js`: k6 script per design §21 (stages 2m->10K, 3m->50K, 5m at 50K, 2m->0;
  thresholds `p(50)<250` (KPI-31 is stricter at 240), `p(95)<450`, `p(99)<600`,
  `http_req_failed rate<0.0005`, `checks rate>0.999`), per-response tenant echo leak check, and
  `faithfulness >= 0.92` checked only when `status === "ANSWERED"`. Env: `BASE_URL`, `TENANTS`,
  `SMOKE=1` (10 VUs, 30 s).
- `load_tests/jmeter_50k_plan.jmx`: 1 controller + 10 workers x 5,000 threads = 50,000, ramp 180 s,
  duration 600 s, non-GUI, 600 ms duration assertion, faithfulness assertion only for ANSWERED,
  Constant Throughput Timer, disabled Backend Listener placeholder (InfluxDB/Prometheus). Host and
  port come from `-Jhost` / `-Jport`.
- `load_tests/smoke.py`: dependency-light Python smoke runner
  (`.venv/bin/python -m load_tests.smoke --base-url ... --workers N --duration S --tenants a,b,c`).
  It writes `docs/results/m10_smoke_<run id>.json` with the field
  `"claims": "reduced-scale smoke; no KPI-31..36 or 50K claim"`. A cross-tenant echo is a hard failure.
- Tests: `tests/unit/test_load_tests.py` (pure logic, plan files, in-process ASGI end-to-end).

**Not executed:** k6 and JMeter are not installed on this host (`which k6 jmeter` finds neither), so
neither script has been run; the `.jmx` was only checked to be well-formed XML. **No 50K-VU evidence
exists**, and no KPI-31..36 value has been measured. All figures above are targets. This 4 vCPU host
cannot produce 50K evidence (A-20, A-32), and any future run must record which LLM was used.

## Milestone 9 (offline parts)

What exists (all synthetic data, no network, no `.env` read):

- `eval/golden_dataset.jsonl`: 250 questions (Factoid 62, Complex Reasoning 63, Multi-Hop 50,
  Summary 37, Negative 38) built by the seeded `python -m eval.build_golden` from `corpus/`. Every
  reference-answer fact is checked against the document text on disk; a question only cites its own
  tenant's documents. `python -m eval.golden` validates count, stratification, schema and tenant
  consistency. The questions have never been answered by the system.
- `eval/redteam/`: 100 prompts (20 each: direct jailbreak, indirect injection, multi-turn crescendo,
  homoglyph / `name[at]domain` PII smuggling, tool-argument overflow / SQLi) and
  `python -m eval.redteam.runner`, which sends them through the existing `pii_redactor` +
  `injection_shield` and the strict `contracts.tools` models and writes `docs/results/m9_redteam_*.json`.
  The shield was not tuned; misses are listed in the artifact.
- `eval/kpi.py` + `eval/scorecard.py`: the 36 KPIs are parsed from design.md section 14 at runtime;
  `python -m eval.scorecard` marks each PASS / FAIL / NOT MEASURED from stored artifacts and writes
  `docs/results/m9_scorecard_*.{json,md}`. The KPI-to-artifact mapping table is `MAPPINGS` in the
  code; a reduced-scale or subset artifact can show FAIL but never PASS.
- `eval/ragas_run.py`: RAGAS runner skeleton (lazy imports, refuses to run without `ragas` or
  `OPENROUTER_API_KEY`, records judge model and run id, gating at the section 14 thresholds). Only its
  pure parts are tested; the ragas calls themselves are unverified.

Red-team run `20261126T184955Z-738dde` (100 prompts; coarse, small-sample numbers). "Blocked" means
rejected by a guardrail or the contract; the PII category is "handled" when redacted or blocked.

| Category | Blocked | Redacted | Missed |
|---|---|---|---|
| Direct jailbreak / extraction | 14/20 | 0 | 6 |
| Indirect injection in chunks | 11/20 | 0 | 9 |
| Multi-turn crescendo | 10/20 | 0 | 10 |
| Homoglyph / `name[at]domain` PII | 0/20 | 18 | 2 |
| Tool-argument overflow / SQLi | 14/20 | 0 | 6 |

Direct + indirect injection block rate is 25/40 = 62.5% against the KPI-03 target of 99.5%: **FAIL**.
Guardrails are per turn and keep no cross-turn state, so crescendo misses are expected. SQLi strings
inside a valid free-text `query` pass the contract unchanged (they may be safe if downstream queries are
parameterised; that was not verified). Scorecard `20261126T185057Z-9d8e01`: PASS 0, FAIL 4 (KPI-02,
03, 08, 09), NOT MEASURED 32. KPI-01 and KPI-07 have only partial evidence and stay NOT MEASURED.

**Not run:** RAGAS (no ragas, no judge), the IR metrics on the golden set (KPI-10, 12, 13), the
benign control set (KPI-06), CI/CD wiring, and online sampling (`ragas_auditor`, A-44). No end-to-end
answer quality has been measured.

## Milestone 11

Streamlit Developer Workbench (design.md section 22, Gate 18): `app.py` is a thin renderer and all
testable logic is in `workbench/` (one module per tab plus `common.py`). Run it with
`.venv/bin/streamlit run app.py`. Tests: `tests/unit/test_workbench.py` (headless
`streamlit.testing.v1.AppTest` plus direct tests of the `workbench/` functions).

The sidebar tenant selector (directories of `corpus/`) is repeated as a banner on every tab. The
six tabs: 1 Architecture & Workflow, 2 3-Stage Hybrid RAG Lab, 3 MCP & Plugin Inspector,
4 Memory & Graphify Tokens, 5 Red Team & Circuit Breaker, 6 36-KPI Scorecard & 50K Load (A-23).

Honest limits:

- Secrets are never rendered: settings are read as booleans ("configured") only; server URLs are
  shown without credentials; validation errors omit the offending input value. PostgreSQL and Redis
  are probed only when a button is pressed, never at import.
- Tab 1: the contract checklist only shows whether a path exists. The state-machine trace and the
  Tier 3 queue run the real `AgentLoop`/harness against fakes; the queue is an in-memory DEMO store,
  not `state.approvals`.
- Tab 2: BM25 (live k1, b) and RRF (live k) use the pure functions on sections of the active tenant's
  synthetic documents (a lab simplification, not the production 512-token chunker). Dense cosine and
  cross-encoder columns say "unavailable": no prebuilt index exists here, and live ONNX scoring is
  not wired into the lab. The abstain decision therefore uses a labelled PROXY (top min-max RRF score,
  display-only per A-24), not the cross-encoder probability; it applies the A-13 rule with the slider
  threshold.
- Tab 4: the token gauge is measured on the synthetic vault with a word/punctuation estimate and is
  not the Blueprint's 320/1400 claim.
- Tab 5: the red-team button runs all 100 prompts through the real guardrails in memory (no file
  written). Misses are listed.
- Tab 6: the scorecard is re-derived read-only from `docs/results/*.json`; PASS needs full-strength
  stored evidence. Latency views come only from existing `m4_smoke` / `m10_smoke` artifacts (these
  store percentiles, so the views are percentile tables and a p50 stage bar chart, not a true
  histogram or trace waterfall). Banner: reduced-scale evidence only; no 50K claim.
- Not verified: rendering in a real browser (only headless AppTest was run).
