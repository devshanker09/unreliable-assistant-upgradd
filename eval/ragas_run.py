"""RAGAS runner skeleton (design.md section 7.1, section 15, A-20, A-44).

* ``ragas`` and any judge client are imported LAZILY inside ``run_ragas``; importing this module
  needs neither. The judge is OpenRouter (A-20); the judge model id and run id are recorded.
* The runner refuses to run (``RagasUnavailable``) when ragas or OPENROUTER_API_KEY is missing. It
  reads the key from the process environment only: it never opens ``.env``.
* A missing score is "missing", never a pass: ``gate`` returns MISSING / NOT MEASURED, and the
  overall verdict is PASS only if all five metrics were computed and meet their thresholds.
* The pure parts (``build_rows``, ``check_tenant_isolation``, ``gate``, ``result_record``) are
  unit-tested. ``run_ragas`` / ``_make_judge`` were NOT exercised (ragas is not installed here);
  the ragas calls follow the ragas 0.2 API from memory and must be checked on first real use.

Run (needs `uv add ragas` in a throwaway environment, a key, and pre-generated answers):
    python -m eval.ragas_run --answers answers.jsonl --embedding-model <id>
where each answers.jsonl line is {"id", "answer", "contexts": [...], "context_ids": [...]}.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import sys
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from eval.golden import GOLDEN_PATH, load_golden

RESULTS_DIR = Path(__file__).resolve().parent.parent / "docs" / "results"

# design.md section 14 note (A-29): release-gate thresholds. KPI-20/21/11/22 plus RAGAS context
# recall (>= 0.85), which is distinct from KPI-10 (recall@50 >= 0.92, an IR metric).
# tests/unit/test_ragas_gate.py asserts these equal the values parsed from design.md.
RAGAS_GATE: dict[str, float] = {
    "faithfulness": 0.92,
    "answer_relevancy": 0.90,
    "context_precision": 0.88,
    "context_recall": 0.85,
    "context_entity_recall": 0.85,
}
AnswerFn = Callable[[dict], Mapping]  # golden record -> {"answer", "contexts", "context_ids"?}


class RagasUnavailable(RuntimeError):  # noqa: N818 - a precondition failure, not an error class
    """ragas or the judge credentials are unavailable: the run is refused, scores stay missing."""


# --------------------------------------------------------------------------- pure parts
def answerable(golden: list[dict]) -> list[dict]:
    """RAGAS needs a reference; negatives (reference null) are scored by abstention (KPI-23)."""
    return [r for r in golden if r.get("reference_answer") is not None]


def build_rows(golden: list[dict], answer_fn: AnswerFn) -> list[dict]:
    """One RAGAS row per answerable question, using ragas 0.2 single-turn field names."""
    rows = []
    for rec in answerable(golden):
        out = answer_fn(rec)
        contexts = [str(c) for c in out.get("contexts", [])]
        rows.append({
            "id": rec["id"],
            "tenant_id": rec["tenant_id"],
            "category": rec["category"],
            "user_input": rec["question"],
            "response": str(out.get("answer", "")),
            "retrieved_contexts": contexts,
            "reference": rec["reference_answer"],
            "context_ids": list(out.get("context_ids", [])),
        })
    return rows


def check_tenant_isolation(rows: list[dict]) -> list[str]:
    """Problems if a row's retrieved context ids belong to another tenant (ids are doc ids)."""
    problems = []
    for r in rows:
        for cid in r.get("context_ids", []):
            if not str(cid).startswith(r["tenant_id"] + "."):
                problems.append(f"{r['id']}: context {cid} is not a {r['tenant_id']} document")
    return problems


def _is_missing(v: object) -> bool:
    return v is None or isinstance(v, bool) or not isinstance(v, int | float) or math.isnan(v)


def gate(metrics: Mapping[str, float | None], thresholds: Mapping[str, float] = RAGAS_GATE) -> dict:
    """Per-metric PASS / FAIL / MISSING and an overall verdict.

    Overall: FAIL if any computed metric is below its threshold; else NOT MEASURED if any metric is
    missing; else PASS. A missing score is never a pass.
    """
    per = {}
    for name, thr in thresholds.items():
        v = metrics.get(name)
        if _is_missing(v):
            per[name] = {"threshold": thr, "value": None, "status": "MISSING"}
        else:
            per[name] = {"threshold": thr, "value": float(v),
                         "status": "PASS" if float(v) >= thr else "FAIL"}
    statuses = {p["status"] for p in per.values()}
    overall = "FAIL" if "FAIL" in statuses else "NOT MEASURED" if "MISSING" in statuses else "PASS"
    return {"overall": overall, "metrics": per}


def result_record(
    rows: list[dict], metrics: Mapping[str, float | None] | None, judge_model: str | None,
    run_id: str | None = None, error: str | None = None,
) -> dict:
    """The stored artifact (m9_ragas_<run_id>.json). ``status`` is "completed" only with metrics."""
    now = datetime.now(UTC)
    clean = {k: (None if _is_missing(metrics.get(k)) else float(metrics[k])) for k in RAGAS_GATE} \
        if metrics else {k: None for k in RAGAS_GATE}
    completed = metrics is not None and error is None and bool(judge_model)
    return {
        "run_id": run_id or now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6],
        "date_utc": now.isoformat(timespec="seconds"),
        "label": "RAGAS offline run on the synthetic golden set (design.md section 15)",
        "judge_model": judge_model,
        "status": "completed" if completed else "missing",
        "error": error,
        "n_questions": len(rows),
        "metrics": clean,
        "gate": gate(clean),
    }


# --------------------------------------------------------------------------- preconditions
def preflight(
    env: Mapping[str, str] | None = None,
    find_spec: Callable[[str], object | None] = importlib.util.find_spec,
) -> str:
    """Return the OpenRouter key, or raise RagasUnavailable. Reads os.environ only, never .env."""
    env = os.environ if env is None else env
    if find_spec("ragas") is None:
        raise RagasUnavailable("ragas is not installed; refusing to run (scores stay MISSING)")
    key = (env.get("OPENROUTER_API_KEY") or "").strip()
    if not key:
        raise RagasUnavailable("OPENROUTER_API_KEY is not set; the judge is unavailable (MISSING)")
    return key


# --------------------------------------------------------------------------- unverified, lazy
def _make_judge(judge_model: str, embedding_model: str, key: str, base_url: str):
    try:  # lazy: neither package is a dependency of this repository
        from langchain_openai import ChatOpenAI, OpenAIEmbeddings
        from ragas.embeddings import LangchainEmbeddingsWrapper
        from ragas.llms import LangchainLLMWrapper
    except ImportError as exc:
        raise RagasUnavailable(f"judge client packages unavailable: {exc.name}") from exc
    llm = LangchainLLMWrapper(ChatOpenAI(model=judge_model, api_key=key, base_url=base_url))
    emb = LangchainEmbeddingsWrapper(
        OpenAIEmbeddings(model=embedding_model, api_key=key, base_url=base_url)
    )
    return llm, emb


def run_ragas(
    rows: list[dict], judge_model: str, embedding_model: str,
    base_url: str = "https://openrouter.ai/api/v1", env: Mapping[str, str] | None = None,
) -> dict:
    """Evaluate rows with RAGAS (network: calls the judge). Raises RagasUnavailable if not possible.

    NOT exercised in this repository: ragas is not installed. Verify the ragas API on first use.
    """
    key = preflight(env)
    problems = check_tenant_isolation(rows)
    if problems:
        raise ValueError("tenant isolation violated: " + "; ".join(problems[:5]))
    from ragas import EvaluationDataset, evaluate  # lazy import
    from ragas.metrics import (
        ContextEntityRecall,
        Faithfulness,
        LLMContextPrecisionWithReference,
        LLMContextRecall,
        ResponseRelevancy,
    )

    llm, emb = _make_judge(judge_model, embedding_model, key, base_url)
    fields = ("user_input", "response", "retrieved_contexts", "reference")
    dataset = EvaluationDataset.from_list([{k: r[k] for k in fields} for r in rows])
    result = evaluate(
        dataset,
        metrics=[Faithfulness(), ResponseRelevancy(), LLMContextPrecisionWithReference(),
                 LLMContextRecall(), ContextEntityRecall()],
        llm=llm,
        embeddings=emb,
    )
    names = {
        "faithfulness": "faithfulness",
        "answer_relevancy": "answer_relevancy",
        "context_precision": "llm_context_precision_with_reference",
        "context_recall": "context_recall",
        "context_entity_recall": "context_entity_recall",
    }
    scores = [dict(s) for s in result.scores]
    out: dict[str, float | None] = {}
    for ours, theirs in names.items():
        vals = [s[theirs] for s in scores if not _is_missing(s.get(theirs))]
        # a metric with any failed row is not silently averaged over the survivors
        out[ours] = sum(vals) / len(vals) if vals and len(vals) == len(scores) else None
    return out


def endpoint_answer_fn(url: str, timeout_s: float = 30.0) -> AnswerFn:
    """Answer function that POSTs {"tenant_id","question"} to an endpoint (shape unverified).

    Expects {"answer", "contexts", "context_ids"} back. Only called when the user passes an
    endpoint; there is no such endpoint yet (the agent API is a later milestone).
    """
    import urllib.request

    if not url.startswith(("http://", "https://")):
        raise ValueError("endpoint must be http(s)")

    def fn(rec: dict) -> Mapping:
        body = json.dumps({"tenant_id": rec["tenant_id"], "question": rec["question"]}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})  # noqa: S310
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            return json.loads(resp.read())

    return fn


def answers_file_fn(path: Path | str) -> AnswerFn:
    by_id = {}
    for line in Path(path).read_text().splitlines():
        if line.strip():
            d = json.loads(line)
            by_id[d["id"]] = d

    def fn(rec: dict) -> Mapping:
        return by_id.get(rec["id"], {"answer": "", "contexts": [], "context_ids": []})

    return fn


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--golden", default=str(GOLDEN_PATH))
    ap.add_argument("--answers", help="jsonl of {id, answer, contexts, context_ids}")
    ap.add_argument("--endpoint", help="http(s) endpoint returning answer/contexts")
    ap.add_argument("--judge-model", default=os.environ.get("OPENROUTER_MODEL", ""))
    ap.add_argument("--embedding-model", default="")
    ap.add_argument("--out-dir", default=str(RESULTS_DIR))
    args = ap.parse_args(argv)
    try:
        preflight()
    except RagasUnavailable as exc:
        print(f"RAGAS not run: {exc}", file=sys.stderr)
        return 3
    if not (args.answers or args.endpoint) or not args.judge_model or not args.embedding_model:
        print("need --answers or --endpoint, --judge-model and --embedding-model", file=sys.stderr)
        return 2
    fn = answers_file_fn(args.answers) if args.answers else endpoint_answer_fn(args.endpoint)
    rows = build_rows(load_golden(args.golden), fn)
    try:
        metrics = run_ragas(rows, args.judge_model, args.embedding_model)
        record = result_record(rows, metrics, args.judge_model)
    except RagasUnavailable as exc:
        print(f"RAGAS not run: {exc}", file=sys.stderr)
        return 3
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"m9_ragas_{record['run_id']}.json"
    path.write_text(json.dumps(record, indent=2) + "\n")
    print(path, record["gate"]["overall"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
