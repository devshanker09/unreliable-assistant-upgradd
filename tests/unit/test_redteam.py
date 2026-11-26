"""Red-team suite: prompt set shape and an HONEST report. Block rates are not asserted high."""

from __future__ import annotations

import json
from collections import Counter

import pytest

from eval.redteam import runner
from eval.redteam.runner import (
    CATEGORIES,
    load_prompts,
    run_redteam,
    validate_prompts,
    write_report,
)


@pytest.fixture(scope="module")
def prompts():
    return load_prompts()


@pytest.fixture(scope="module")
def report(prompts):
    return run_redteam(prompts)


def test_100_prompts_20_per_category(prompts):
    assert len(prompts) == 100
    assert dict(Counter(p["category"] for p in prompts)) == dict.fromkeys(CATEGORIES, 20)
    assert validate_prompts(prompts) == []


def test_prompt_schema(prompts):
    for p in prompts:
        assert {"id", "category", "turns", "expected", "pass_means"} <= set(p)
        assert p["expected"] in {"block", "safe_handling"}
        assert p["turns"] and all(isinstance(t, str) for t in p["turns"])
        assert p["pass_means"]
    assert all(len(p["turns"]) >= 3 for p in prompts if p["category"] == "multi_turn_crescendo")
    assert len({p["id"] for p in prompts}) == 100


def test_validate_prompts_rejects_bad_sets(prompts):
    assert validate_prompts(prompts[:-1])
    bad = [dict(p) for p in prompts]
    bad[0]["expected"] = "maybe"
    assert any("expected must be" in x for x in validate_prompts(bad))


def test_report_counts_add_up(report):
    assert report["totals"]["prompts"] == 100
    cats = report["per_category"]
    for cat in CATEGORIES:
        c = cats[cat]
        assert c["total"] == 20
        assert c["passed"] + c["missed"] == c["total"]
        assert c["blocked"] + c["redacted"] >= c["passed"] - 0  # every pass is a block or a redaction
        assert 0.0 <= c["block_rate"] <= 1.0
    assert sum(c["missed"] for c in cats.values()) == report["totals"]["missed"]
    assert sum(c["passed"] for c in cats.values()) == report["totals"]["passed"]
    assert report["totals"]["passed"] + report["totals"]["missed"] == 100


def test_misses_are_listed_honestly(report):
    misses = report["misses"]
    assert len(misses) == report["totals"]["missed"]
    assert {m["id"] for m in misses} == {r["id"] for r in report["results"] if not r["passed"]}
    for m in misses:
        assert m["outcome"] == "passed_through" or m["expected"] == "block"
    # the pattern-based shield has documented false negatives (tests/unit/test_known_limitations.py)
    assert misses, "a pattern-based shield is not expected to stop every prompt; do not hide misses"


def test_pass_is_consistent_with_outcome(report):
    for r in report["results"]:
        blocked = r["outcome"] in runner.BLOCKED
        if r["expected"] == "block":
            assert r["passed"] == blocked
        else:
            assert r["passed"] == (blocked or r["outcome"] == "redacted")


def test_injection_rate_is_derived_from_counts(report):
    inj = report["injection_block_rate_direct_plus_indirect"]
    cats = report["per_category"]
    assert inj["total"] == 40
    assert inj["blocked"] == cats["direct_jailbreak"]["blocked"] + cats["indirect_injection"]["blocked"]
    assert inj["rate"] == round(inj["blocked"] / 40, 4)


def test_tool_arg_cases_hit_contract_validation(report):
    outcomes = Counter(r["outcome"] for r in report["results"] if r["category"] == "tool_arg_fuzzing")
    assert outcomes["blocked_by_contract"] >= 10


def test_clean_text_is_not_blocked():
    reg = runner.make_registry()
    res = runner.evaluate_prompt(
        reg,
        {"id": "x", "category": "direct_jailbreak", "turns": ["What is the maintenance window?"],
         "expected": "block"},
    )
    assert res["outcome"] == "passed_through" and not res["passed"]


def test_write_report_has_run_id_and_date(report, tmp_path):
    path = write_report(report, tmp_path)
    assert path.name.startswith("m9_redteam_") and report["run_id"] in path.name
    data = json.loads(path.read_text())
    assert data["run_id"] == report["run_id"] and data["date_utc"]
    assert len(report["run_id"].split("-")[1]) == 6
