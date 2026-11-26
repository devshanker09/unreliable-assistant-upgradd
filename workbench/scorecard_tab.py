"""Tab 6: KPI scorecard (from stored artifacts) and latency evidence (only artifacts that exist)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from eval.scorecard import build_scorecard, latest_artifact
from workbench.common import RESULTS_DIR

BANNER = "Reduced-scale evidence only; no 50K claim."
STATUSES = ("PASS", "FAIL", "NOT MEASURED")


def scorecard_view(results_dir: Path = RESULTS_DIR) -> dict[str, Any]:
    """Re-derive the scorecard from docs/results/*.json (read-only; nothing is written). A KPI
    is PASS only when eval.scorecard finds full-strength stored evidence that meets the target."""
    card = build_scorecard(results_dir)
    rows = [
        {
            "KPI": r["id"], "name": r["name"], "threshold": r["raw_threshold"],
            "status": r["status"], "value": r["value"],
            "source_artifact": r["source_artifact"] or "none", "note": r["note"],
        }
        for r in card["kpis"]
    ]  # fmt: skip
    return {"counts": card["counts"], "rows": rows, "total": len(rows)}


def latency_evidence(results_dir: Path = RESULTS_DIR) -> dict[str, Any]:
    """Stage latency (m4_smoke) and load-smoke latency (m10_smoke). Missing artifact -> NOT
    MEASURED. Artifacts hold percentiles, not raw samples, so these are percentile bars (not a
    true histogram) and a stage waterfall of p50 values."""
    out: dict[str, Any] = {"m4": None, "m10": None}
    m4 = latest_artifact(results_dir, "m4_smoke_")
    if m4:
        path, art = m4
        res = (art.get("results") or [{}])[0]
        stages = res.get("stage_ms") or {}
        out["m4"] = {
            "artifact": path.name, "label": art.get("label"), "precision": res.get("precision"),
            "samples": res.get("samples"),
            "stages": [{"stage": k, **{q: v.get(q) for q in ("p50", "p95", "max")}}
                       for k, v in stages.items()],
        }  # fmt: skip
        spans, t = [], 0.0
        for k, v in stages.items():
            if v.get("p50") is not None:
                spans.append({"stage": k, "start_ms": round(t, 2), "p50_ms": v["p50"]})
                t += v["p50"]
        out["m4"]["waterfall"] = spans
    m10 = latest_artifact(results_dir, "m10_smoke_")
    if m10:
        path, art = m10
        lat = art.get("latency_ms") or {}
        out["m10"] = {"artifact": path.name, "claims": art.get("claims"),
                      "latency_ms": {k: lat.get(k) for k in ("p50", "p95", "max") if k in lat},
                      "requests": art.get("requests")}  # fmt: skip
    return out
