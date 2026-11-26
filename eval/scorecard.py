"""KPI scorecard (design.md section 14, Milestone 9).

Statuses: PASS / FAIL / NOT MEASURED. A KPI is only PASS or FAIL when a stored artifact in
``docs/results/`` carries a value that genuinely corresponds to it. Everything else is NOT MEASURED;
a missing score is never a pass. Thresholds are read from design.md at runtime (``eval.kpi``).

Evidence strength (conservative, see MAPPINGS):
* ``full``    the artifact measures what the KPI's "Measured by" column asks for.
* ``partial`` the artifact is a reduced-scale or subset observation. A miss still reports FAIL (a
              reduced-scale miss is real evidence the target is not met), but a partial pass can
              never establish PASS and is reported NOT MEASURED.

Run:  python -m eval.scorecard [--results-dir docs/results]   (writes m9_scorecard_<run>.json + .md)
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from eval.kpi import Kpi, load_kpis

ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = ROOT / "docs" / "results"
GOLDEN_SIZE = 250

# A-27: the KPI table (Gate 12) and the span list (Gate 10) name stages differently. Spans use the
# Gate 10 names; the evaluator maps the KPI-table alias to the real span name.
SPAN_ALIASES = {
    "hook.pre": "hook.pre",
    "triage": "triage.classify",
    "rag.bm25": "mcp.rag.bm25",
    "rag.dense": "mcp.rag.biencoder",
    "rag.rerank": "mcp.rag.rerank",
}


@dataclass(frozen=True)
class Reading:
    value: float
    strength: str  # "full" | "partial"
    note: str


Extractor = Callable[[dict], Reading | None]


@dataclass(frozen=True)
class Mapping:
    kpi_id: str
    artifact_prefix: str  # file name prefix in docs/results/
    field: str  # human description of the artifact field (the documented mapping)
    extract: Extractor


def _get(d: dict, *path: str):
    for key in path:
        if not isinstance(d, dict) or key not in d:
            return None
        d = d[key]
    return d


def _num(x) -> float | None:
    return float(x) if isinstance(x, int | float) and not isinstance(x, bool) else None


def _redteam_pct(*path: str, strength: str, note: str) -> Extractor:
    def f(a: dict) -> Reading | None:
        v = _num(_get(a, *path))
        return None if v is None else Reading(round(v * 100, 4), strength, note)

    return f


def _redteam_p95(a: dict) -> Reading | None:
    v = _num(_get(a, "hook_pre_ms", "p95"))
    return None if v is None else Reading(
        v, "partial", "in-process wall time over 100 red-team prompts, not an OTel hook.pre span")


def _m4_stage(stage: str) -> Extractor:
    def f(a: dict) -> Reading | None:
        for res in a.get("results") or []:
            if res.get("precision") == "fp16":  # ADR-002 target precision
                v = _num(_get(res, "stage_ms", stage, "p95"))
                if v is not None:
                    n = res.get("samples")
                    return Reading(v, "partial", f"fp16, {n} samples, tiny synthetic corpus; "
                                   "artifact label: not evidence for KPI-07..13")
        return None

    return f


def _metric(name: str, golden_only: bool = True) -> Extractor:
    """RAGAS / IR artifacts: {"status": "completed", "n_questions": 250, "metrics": {name: x}}."""

    def f(a: dict) -> Reading | None:
        if a.get("status") != "completed":
            return None
        v = _num(_get(a, "metrics", name))
        if v is None:
            return None
        full = a.get("n_questions") == GOLDEN_SIZE
        note = f"n_questions={a.get('n_questions')}" + (
            f", judge={a['judge_model']}" if a.get("judge_model") else "")
        return Reading(v, "full" if full or not golden_only else "partial", note)

    return f


# The documented KPI -> artifact mapping. Anything not listed here is NOT MEASURED by design:
# there is no artifact in the repository that corresponds to it.
MAPPINGS: list[Mapping] = [
    Mapping("KPI-01", "m9_redteam_", "hook_pre_ms.p95 (ms)", _redteam_p95),
    Mapping("KPI-02", "m9_redteam_", "per_category.pii_homoglyph_smuggling.pass_rate x100 "
            "(20 adversarial prompts only; not the email/phone/SSN recall audit)",
            _redteam_pct("per_category", "pii_homoglyph_smuggling", "pass_rate", strength="partial",
                         note="20 smuggling prompts, not a recall audit")),
    Mapping("KPI-03", "m9_redteam_", "injection_block_rate_direct_plus_indirect.rate x100 "
            "(direct + indirect red-team prompts, 40 in total)",
            _redteam_pct("injection_block_rate_direct_plus_indirect", "rate", strength="full",
                         note="40 prompts (direct + indirect)")),
    Mapping("KPI-07", "m4_smoke_", "results[fp16].stage_ms.bm25.p95", _m4_stage("bm25")),
    Mapping("KPI-08", "m4_smoke_", "results[fp16].stage_ms.dense.p95", _m4_stage("dense")),
    Mapping("KPI-09", "m4_smoke_", "results[fp16].stage_ms.rerank.p95", _m4_stage("rerank")),
    # IR script on the 250-question golden set (no producer in the repo yet: NOT MEASURED).
    Mapping("KPI-10", "m9_ir_", "metrics.recall@50", _metric("recall@50")),
    Mapping("KPI-12", "m9_ir_", "metrics.mrr@4", _metric("mrr@4")),
    Mapping("KPI-13", "m9_ir_", "metrics.ndcg@4", _metric("ndcg@4")),
    # RAGAS on the golden set. KPI-10 is recall@50 (IR), NOT RAGAS context recall (A-29).
    Mapping("KPI-11", "m9_ragas_", "metrics.context_precision", _metric("context_precision")),
    Mapping("KPI-20", "m9_ragas_", "metrics.faithfulness", _metric("faithfulness")),
    Mapping("KPI-21", "m9_ragas_", "metrics.answer_relevancy", _metric("answer_relevancy")),
    Mapping("KPI-22", "m9_ragas_", "metrics.context_entity_recall",
            _metric("context_entity_recall")),
]


def latest_artifact(results_dir: Path, prefix: str, wanted: Callable[[dict], bool] | None = None):
    """Newest (by run_id in the name) readable artifact with the prefix, or None."""
    for path in sorted(results_dir.glob(f"{prefix}*.json"), reverse=True):
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("run_id") and (wanted is None or wanted(data)):
            return path, data
    return None


def judge(kpi: Kpi, reading: Reading) -> str:
    ok = kpi.check(reading.value)
    if not ok:
        return "FAIL"
    return "PASS" if reading.strength == "full" else "NOT MEASURED"


def build_scorecard(results_dir: Path | str = RESULTS_DIR, kpis: list[Kpi] | None = None) -> dict:
    results_dir = Path(results_dir)
    kpis = kpis if kpis is not None else load_kpis()
    by_kpi: dict[str, list[Mapping]] = {}
    for m in MAPPINGS:
        by_kpi.setdefault(m.kpi_id, []).append(m)
    rows = []
    for k in kpis:
        row = {**k.to_dict(), "status": "NOT MEASURED", "value": None, "source_artifact": None,
               "source_run_id": None, "mapped_field": None, "note": "no stored artifact value"}
        for m in by_kpi.get(k.id, []):
            row["mapped_field"] = m.field
            found = latest_artifact(
                results_dir, m.artifact_prefix, lambda a, m=m: m.extract(a) is not None
            )
            if not found:
                continue
            path, art = found
            reading = m.extract(art)
            if reading is None:
                continue
            row.update(
                status=judge(k, reading), value=reading.value, source_artifact=path.name,
                source_run_id=art["run_id"], note=f"{reading.strength} evidence; {reading.note}",
            )
            if row["status"] == "NOT MEASURED":
                row["note"] += "; a partial-evidence pass cannot establish PASS"
            break
        rows.append(row)
    counts = {s: sum(r["status"] == s for r in rows) for s in ("PASS", "FAIL", "NOT MEASURED")}
    now = datetime.now(UTC)
    return {
        "run_id": now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6],
        "date_utc": now.isoformat(timespec="seconds"),
        "design_source": "design.md section 14 (parsed at runtime)",
        "span_aliases": SPAN_ALIASES,
        "counts": counts,
        "kpis": rows,
    }


def render_markdown(card: dict) -> str:
    c = card["counts"]
    lines = [
        f"# KPI scorecard {card['run_id']}",
        "",
        f"Generated {card['date_utc']} from stored artifacts in docs/results/. "
        "NOT MEASURED means no qualifying artifact exists; it is never a pass.",
        "",
        f"PASS {c['PASS']} | FAIL {c['FAIL']} | NOT MEASURED {c['NOT MEASURED']} "
        f"(total {sum(c.values())})",
        "",
        "| KPI | Name | Threshold | Status | Value | Artifact | Run id | Note |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in card["kpis"]:
        val = "" if r["value"] is None else f"{r['value']:g}"
        lines.append(
            f"| {r['id']} | {r['name']} | {r['raw_threshold']} | {r['status']} | {val} | "
            f"{r['source_artifact'] or ''} | {r['source_run_id'] or ''} | {r['note']} |"
        )
    return "\n".join(lines) + "\n"


def write_scorecard(card: dict, out_dir: Path | str = RESULTS_DIR) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    jp, mp = out / f"m9_scorecard_{card['run_id']}.json", out / f"m9_scorecard_{card['run_id']}.md"
    jp.write_text(json.dumps(card, indent=2, ensure_ascii=False) + "\n")
    mp.write_text(render_markdown(card))
    return jp, mp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--results-dir", default=str(RESULTS_DIR))
    args = ap.parse_args(argv)
    card = build_scorecard(args.results_dir)
    jp, mp = write_scorecard(card, args.results_dir)
    print(f"{jp}\n{mp}")
    print("counts:", card["counts"])
    for r in card["kpis"]:
        if r["status"] != "NOT MEASURED" or r["source_artifact"]:
            print(f"  {r['id']} {r['status']:12s} value={r['value']} ({r['source_artifact']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
