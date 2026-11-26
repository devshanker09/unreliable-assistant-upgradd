"""Milestone 4 smoke benchmark: stage latency on THIS host vs the design budgets (§5.1, §13.6).

Honest by construction: budgets are read from the design constants and compared mechanically; a
missed target is reported as MISSED, never adjusted. The corpus is tiny and synthetic, so the IR
numbers are a smoke check, not KPI-10..13 evidence. Writes ``docs/results/m4_smoke_<run>.json``.

Usage:  python -m eval.bench_retrieval [--reps N] [--precision fp16|fp32|both]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import statistics
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from tokenizers import Tokenizer

from api.config import Settings
from eval.ir_metrics import mrr_at_k, ndcg_at_k, percentile, precision_at_k, recall_at_k
from retrieval.ingest import ingest_tenant
from retrieval.models_onnx import OnnxBiEncoder, OnnxReranker
from retrieval.pipeline import HybridRetriever
from retrieval.shards import ShardRef, ShardStore

ROOT = Path(__file__).resolve().parents[1]
# Design budgets (ms), design.md §5.1 / KPI-07..09. p95 targets. Never edited here.
BUDGET_MS = {"bm25": 12.0, "dense": 25.0, "rrf": 3.0, "rerank": 45.0}
HYBRID_TIMEOUT_MS = 150.0  # mcp_config.json timeout_ms for hybrid-rag (design NFR-08)

# (tenant, query, relevant doc suffix). Synthetic, written for this benchmark.
QUERIES = [
    ("acme-demo", "What are the steps to provision a Cloudbox tenant?", "provisioning"),
    ("acme-demo", "Which subscription tiers does Cloudbox offer?", "tiers"),
    ("acme-demo", "When is the Cloudbox maintenance window?", "maintenance"),
    ("acme-demo", "How long are Cloudbox backups retained?", "backup"),
    ("acme-demo", "What should the onboarding checklist confirm?", "onboarding"),
    ("acme-demo", "How are service credentials rotated?", "runbook"),
    ("globex-demo", "How do I provision an Orbitdesk organisation?", "provisioning"),
    ("globex-demo", "List the Orbitdesk subscription tiers", "tiers"),
    ("globex-demo", "When does Orbitdesk maintenance happen?", "maintenance"),
    ("globex-demo", "What is the Orbitdesk backup retention?", "backup"),
    ("globex-demo", "Orbitdesk onboarding checklist items", "onboarding"),
    ("globex-demo", "Who reviews role assignments each quarter?", "runbook"),
    ("initech-demo", "Provisioning steps for a Lattice workspace", "provisioning"),
    ("initech-demo", "Which Lattice tiers exist?", "tiers"),
    ("initech-demo", "Lattice maintenance window schedule", "maintenance"),
    ("initech-demo", "How long does Lattice keep backups?", "backup"),
    ("initech-demo", "What does the Lattice onboarding checklist cover?", "onboarding"),
    ("initech-demo", "How are archived workspaces decommissioned?", "runbook"),
]
OUT_OF_SCOPE = [
    "What is the capital of France?",
    "Give me a recipe for pancakes",
    "Who won the football world cup in 2010?",
    "Explain quantum entanglement simply",
    "How tall is Mount Everest?",
    "Write a poem about the sea",
]


def host_info() -> dict:
    cpu = "unknown"
    try:
        cpu = next(
            line.split(":", 1)[1].strip() for line in open("/proc/cpuinfo") if "model name" in line
        )
    except (OSError, StopIteration):
        pass
    return {
        "cpu_model": cpu,
        "logical_cpus": os.cpu_count(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "gpu": "none (CPU execution provider)",
    }


def run_precision(precision: str, settings: Settings, reps: int) -> dict:
    emb = OnnxBiEncoder(settings.models_dir, precision)
    rer = OnnxReranker(settings.models_dir, precision)
    tok = Tokenizer.from_file(str(settings.models_dir / "bge-large-en-v1.5" / "tokenizer.json"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for t in sorted(
            {q[0] for q in QUERIES}
        ):  # ingest without a registry: benchmark-local shards
            ingest_tenant(t, ROOT / "corpus" / t, emb, tok, root, None)

        class DirectResolver:  # no database needed to time the pipeline itself
            def resolve(self, tenant):
                p = root / tenant
                m = hashlib.sha256((p / "shard.json").read_bytes()).hexdigest()
                j = json.loads((p / "shard.json").read_text())
                return ShardRef(tenant, p, m, j["chunk_count"], j["embedder"]["name"], emb.revision)

        store = ShardStore(DirectResolver(), emb.revision)
        retr = HybridRetriever(store, emb, rer, settings.rag_pool_size)
        for t, q, _ in QUERIES[:3]:  # warm-up (session init, caches); excluded from timings
            retr.retrieve(t, q)
        stage: dict[str, list[float]] = {k: [] for k in BUDGET_MS}
        total: list[float] = []
        rel_metrics = {"mrr@4": [], "ndcg@4": [], "precision@4": [], "doc_recall@pool": []}
        for rep in range(reps):
            for n, (t, q, rel) in enumerate(QUERIES):
                t0 = time.perf_counter()
                r = retr.retrieve(t, q, debug=True)
                total.append((time.perf_counter() - t0) * 1000)
                print(
                    f"[{precision}] rep {rep + 1}/{reps} q {n + 1}/{len(QUERIES)} "
                    f"{total[-1]:.0f} ms",
                    file=sys.stderr,
                    flush=True,
                )
                for k in BUDGET_MS:
                    stage[k].append(r.stage_ms[k])
                shard = store.get(t)
                doc_of = {c.chunk_id: c.doc_id for c in shard.chunks}
                ranked_docs = []
                for cid, _s in r.debug["rerank"]:
                    d = doc_of[cid]
                    if d not in ranked_docs:
                        ranked_docs.append(d)
                relevant = {f"{t}.{rel}"}
                rel_metrics["mrr@4"].append(mrr_at_k(ranked_docs, relevant, 4))
                rel_metrics["ndcg@4"].append(ndcg_at_k(ranked_docs, relevant, 4))
                rel_metrics["precision@4"].append(precision_at_k(ranked_docs, relevant, 4))
                pool_docs = {doc_of[h] for h, *_ in r.debug["fused"]}
                rel_metrics["doc_recall@pool"].append(recall_at_k(list(pool_docs), relevant, 40))
        abst, emit = [], []
        for q in OUT_OF_SCOPE:
            r = retr.retrieve("acme-demo", q)
            abst.append(r.abstain)
            emit.append(r.abstention.emit_ms if r.abstention else float("nan"))
        in_scope_abstain = sum(retr.retrieve(t, q).abstain for t, q, _ in QUERIES)
        retr.close()
    res = {
        "precision": precision,
        "samples": len(total),
        "stage_ms": {
            k: {
                "p50": round(statistics.median(v), 2),
                "p95": round(percentile(v, 95), 2),
                "max": round(max(v), 2),
            }
            for k, v in stage.items()
        },
        "end_to_end_retrieval_ms": {
            "p50": round(statistics.median(total), 2),
            "p95": round(percentile(total, 95), 2),
        },
        "smoke_ir": {k: round(statistics.mean(v), 3) for k, v in rel_metrics.items()},
        "abstention": {
            "out_of_scope_abstained": f"{sum(abst)}/{len(abst)}",
            "in_scope_wrongly_abstained": f"{in_scope_abstain}/{len(QUERIES)}",
            "emit_ms_p95_A26_definition": round(percentile([e for e in emit if e == e], 95), 3),
        },
        "targets": {},
    }
    for k, budget in BUDGET_MS.items():
        p95 = res["stage_ms"][k]["p95"]
        res["targets"][k] = {
            "budget_p95_ms": budget,
            "measured_p95_ms": p95,
            "status": "MET" if p95 <= budget else "MISSED",
        }
    # the parallel stages overlap, so the retrieval wall time is max(bm25, dense) + rrf + rerank
    res["end_to_end_retrieval_ms"]["vs_150ms_mcp_timeout"] = (
        "MET" if res["end_to_end_retrieval_ms"]["p95"] <= HYBRID_TIMEOUT_MS else "MISSED"
    )
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--precision", choices=["fp16", "fp32", "both"], default="both")
    a = ap.parse_args()
    s = Settings()
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    precisions = ["fp16", "fp32"] if a.precision == "both" else [a.precision]
    artifact = {
        "run_id": run_id,
        "date_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "label": (
            "reduced-scale smoke on a development host; "
            "NOT evidence for KPI-07..13 or any 50K claim"
        ),
        "host": host_info(),
        "reps": a.reps,
        "corpus": "synthetic, 3 tenants",
        "config": {
            "onnx_runtime_threads": os.cpu_count(),
            "rag_timeout_ms_default": 150,
            "rag_timeout_ms_in_effect": s.rag_timeout_ms,
        },
        "results": [run_precision(p, s, a.reps) for p in precisions],
    }
    out = ROOT / "docs" / "results" / f"m4_smoke_{run_id}.json"
    out.write_text(json.dumps(artifact, indent=2) + "\n")
    print(
        json.dumps(
            {
                "artifact": str(out.relative_to(ROOT)),
                "summary": [
                    {
                        "precision": r["precision"],
                        "targets": {
                            k: v["status"]
                            + f" p95={v['measured_p95_ms']}ms (budget {v['budget_p95_ms']})"
                            for k, v in r["targets"].items()
                        },
                        "e2e_p95_ms": r["end_to_end_retrieval_ms"]["p95"],
                    }
                    for r in artifact["results"]
                ],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
