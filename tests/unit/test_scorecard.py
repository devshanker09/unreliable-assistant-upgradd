"""KPI scorecard: 36 KPIs parsed from design.md, NOT MEASURED stays NOT MEASURED."""

from __future__ import annotations

import json
import re

import pytest

from eval import scorecard
from eval.kpi import DESIGN_PATH, load_kpis, parse_threshold
from eval.scorecard import SPAN_ALIASES, build_scorecard, render_markdown, write_scorecard


def test_exactly_36_kpis_with_design_thresholds():
    kpis = load_kpis()
    assert len(kpis) == 36
    assert [k.number for k in kpis] == list(range(1, 37))
    text = DESIGN_PATH.read_text()
    for k in kpis:
        row = re.search(rf"^\| {k.number:02d} \|.*$", text, re.MULTILINE).group(0)
        assert k.raw_threshold in row
        assert k.comparator in {">=", "<=", "=="}
    by = {k.id: k for k in kpis}
    assert (by["KPI-03"].comparator, by["KPI-03"].threshold, by["KPI-03"].unit) == (">=", 99.5, "%")
    assert (by["KPI-09"].comparator, by["KPI-09"].threshold, by["KPI-09"].unit) == ("<=", 45.0, "ms")
    assert (by["KPI-16"].comparator, by["KPI-16"].threshold) == ("==", 100.0)
    assert (by["KPI-29"].threshold, by["KPI-29"].unit) == (0.45, "USD")
    assert (by["KPI-35"].threshold, by["KPI-35"].unit) == (8500.0, "RPS")
    assert by["KPI-33"].threshold == 590.0


def test_parse_threshold_forms():
    assert parse_threshold("≥ 0.92") == (">=", 0.92, "")
    assert parse_threshold("100.0% (0 leaks)") == ("==", 100.0, "%")
    assert parse_threshold("≤ 590 ms (< 600)") == ("<=", 590.0, "ms")
    with pytest.raises(ValueError):
        parse_threshold("n/a")


def test_empty_results_dir_means_everything_not_measured(tmp_path):
    card = build_scorecard(tmp_path)
    assert len(card["kpis"]) == 36
    assert card["counts"] == {"PASS": 0, "FAIL": 0, "NOT MEASURED": 36}
    assert all(r["source_artifact"] is None and r["value"] is None for r in card["kpis"])


def _write(d, name, data):
    (d / name).write_text(json.dumps(data))


def test_full_evidence_pass_and_fail(tmp_path):
    _write(tmp_path, "m9_redteam_20261201T000000Z-aaaaaa.json", {
        "run_id": "20261201T000000Z-aaaaaa",
        "injection_block_rate_direct_plus_indirect": {"rate": 1.0},
    })
    by = {r["id"]: r for r in build_scorecard(tmp_path)["kpis"]}
    assert by["KPI-03"]["status"] == "PASS" and by["KPI-03"]["value"] == 100.0
    assert by["KPI-03"]["source_run_id"] == "20261201T000000Z-aaaaaa"
    _write(tmp_path, "m9_redteam_20261202T000000Z-bbbbbb.json", {
        "run_id": "20261202T000000Z-bbbbbb",
        "injection_block_rate_direct_plus_indirect": {"rate": 0.625},
    })
    by = {r["id"]: r for r in build_scorecard(tmp_path)["kpis"]}
    assert by["KPI-03"]["status"] == "FAIL"  # the newest artifact wins
    assert by["KPI-03"]["source_artifact"] == "m9_redteam_20261202T000000Z-bbbbbb.json"


def test_partial_evidence_can_fail_but_never_pass(tmp_path):
    _write(tmp_path, "m4_smoke_20261118T000000Z-cccccc.json", {
        "run_id": "20261118T000000Z-cccccc",
        "results": [{"precision": "fp16", "samples": 18, "stage_ms": {
            "bm25": {"p95": 0.3}, "dense": {"p95": 360.0}, "rerank": {"p95": 47000.0}}}],
    })
    by = {r["id"]: r for r in build_scorecard(tmp_path)["kpis"]}
    assert by["KPI-07"]["status"] == "NOT MEASURED" and by["KPI-07"]["value"] == 0.3
    assert by["KPI-08"]["status"] == "FAIL"
    assert by["KPI-09"]["status"] == "FAIL"


def test_ragas_artifact_missing_judge_is_not_a_pass(tmp_path):
    _write(tmp_path, "m9_ragas_20261201T000000Z-dddddd.json", {
        "run_id": "20261201T000000Z-dddddd", "status": "missing", "n_questions": 212,
        "metrics": {"faithfulness": None},
    })
    by = {r["id"]: r for r in build_scorecard(tmp_path)["kpis"]}
    assert by["KPI-20"]["status"] == "NOT MEASURED"


def test_ragas_value_on_partial_golden_set_cannot_pass(tmp_path):
    _write(tmp_path, "m9_ragas_20261201T000000Z-eeeeee.json", {
        "run_id": "20261201T000000Z-eeeeee", "status": "completed", "n_questions": 10,
        "metrics": {"faithfulness": 0.99, "answer_relevancy": 0.5}, "judge_model": "j",
    })
    by = {r["id"]: r for r in build_scorecard(tmp_path)["kpis"]}
    assert by["KPI-20"]["status"] == "NOT MEASURED"
    assert by["KPI-21"]["status"] == "FAIL"


def test_unreadable_artifact_is_ignored(tmp_path):
    (tmp_path / "m9_redteam_20261201T000000Z-ffffff.json").write_text("{not json")
    assert build_scorecard(tmp_path)["counts"]["NOT MEASURED"] == 36


def test_mapping_only_references_real_kpis_and_has_aliases():
    ids = {k.id for k in load_kpis()}
    assert {m.kpi_id for m in scorecard.MAPPINGS} <= ids
    # KPIs with no corresponding artifact field must not be mapped (load, 5xx, cost, ...)
    assert not {m.kpi_id for m in scorecard.MAPPINGS} & {f"KPI-{n}" for n in range(31, 37)}
    assert SPAN_ALIASES["rag.dense"] == "mcp.rag.biencoder"
    assert SPAN_ALIASES["triage"] == "triage.classify"


def test_outputs_written_and_real_results_counts_add_up(tmp_path):
    card = build_scorecard()  # the repository's stored artifacts
    assert sum(card["counts"].values()) == 36
    jp, mp = write_scorecard(card, tmp_path)
    assert json.loads(jp.read_text())["counts"] == card["counts"]
    md = render_markdown(card)
    assert md.count("| KPI-") == 36 and "NOT MEASURED" in md
