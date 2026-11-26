"""RAGAS runner pure parts: gating, row building, refusal when ragas/judge unavailable."""

from __future__ import annotations

import re
import sys

import pytest

from eval import ragas_run
from eval.golden import load_golden
from eval.kpi import DESIGN_PATH, load_kpis
from eval.ragas_run import (
    RAGAS_GATE,
    RagasUnavailable,
    build_rows,
    check_tenant_isolation,
    gate,
    preflight,
    result_record,
)

ALL_GOOD = {k: v + 0.01 for k, v in RAGAS_GATE.items()}


def test_thresholds_equal_design_section_14():
    by = {k.id: k.threshold for k in load_kpis()}
    assert RAGAS_GATE["faithfulness"] == by["KPI-20"] == 0.92
    assert RAGAS_GATE["answer_relevancy"] == by["KPI-21"] == 0.90
    assert RAGAS_GATE["context_precision"] == by["KPI-11"] == 0.88
    assert RAGAS_GATE["context_entity_recall"] == by["KPI-22"] == 0.85
    note = DESIGN_PATH.read_text()
    assert re.search(r"context recall ≥ 0\.85", note)
    assert RAGAS_GATE["context_recall"] == 0.85


def test_gate_pass_fail_missing():
    assert gate(ALL_GOOD)["overall"] == "PASS"
    assert gate(dict(RAGAS_GATE))["overall"] == "PASS"  # exactly at threshold passes
    low = {**ALL_GOOD, "faithfulness": 0.919}
    g = gate(low)
    assert g["overall"] == "FAIL" and g["metrics"]["faithfulness"]["status"] == "FAIL"


def test_missing_score_is_never_a_pass():
    for bad in (None, float("nan")):
        g = gate({**ALL_GOOD, "context_recall": bad})
        assert g["overall"] == "NOT MEASURED"
        assert g["metrics"]["context_recall"]["status"] == "MISSING"
    assert gate({})["overall"] == "NOT MEASURED"
    assert gate({**ALL_GOOD, "faithfulness": None, "answer_relevancy": 0.1})["overall"] == "FAIL"


def test_build_rows_skips_negatives_and_uses_ragas_fields():
    golden = load_golden()
    rows = build_rows(golden, lambda rec: {"answer": "a", "contexts": ["c"], "context_ids": []})
    assert len(rows) == 250 - 38
    assert {"user_input", "response", "retrieved_contexts", "reference"} <= set(rows[0])
    assert all(r["reference"] for r in rows)


def test_tenant_isolation_check():
    rows = [{"id": "g-1", "tenant_id": "acme-demo", "context_ids": ["acme-demo.tiers"]},
            {"id": "g-2", "tenant_id": "acme-demo", "context_ids": ["globex-demo.tiers"]}]
    problems = check_tenant_isolation(rows)
    assert len(problems) == 1 and "g-2" in problems[0]


def test_refuses_without_ragas_or_key():
    with pytest.raises(RagasUnavailable, match="ragas is not installed"):
        preflight({"OPENROUTER_API_KEY": "k"}, find_spec=lambda n: None)
    with pytest.raises(RagasUnavailable, match="OPENROUTER_API_KEY"):
        preflight({}, find_spec=lambda n: object())
    with pytest.raises(RagasUnavailable):
        preflight({"OPENROUTER_API_KEY": "  "}, find_spec=lambda n: object())
    assert preflight({"OPENROUTER_API_KEY": "k"}, find_spec=lambda n: object()) == "k"


def test_run_ragas_refuses_before_any_import_or_network(monkeypatch):
    monkeypatch.setitem(sys.modules, "ragas", None)  # any import of ragas would fail
    with pytest.raises(RagasUnavailable):
        ragas_run.run_ragas([], "judge", "emb", env={})


def test_importing_module_does_not_import_ragas():
    assert "ragas" not in sys.modules or sys.modules["ragas"] is None


def test_result_record_status_and_judge():
    rec = result_record([{}] * 3, ALL_GOOD, "some/judge")
    assert rec["status"] == "completed" and rec["judge_model"] == "some/judge"
    assert rec["gate"]["overall"] == "PASS" and rec["n_questions"] == 3 and rec["run_id"]
    miss = result_record([], None, None, error="judge unavailable")
    assert miss["status"] == "missing" and miss["gate"]["overall"] == "NOT MEASURED"
    assert all(v is None for v in miss["metrics"].values())
    nojudge = result_record([], ALL_GOOD, None)
    assert nojudge["status"] == "missing"
