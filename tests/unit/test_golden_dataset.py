"""Golden dataset (design.md section 15): exact size, stratification, schema, tenant isolation."""

from __future__ import annotations

import copy
import json
from collections import Counter

import pytest

from eval import build_golden
from eval.golden import (
    EXPECTED_COUNTS,
    FIELDS,
    GOLDEN_PATH,
    corpus_doc_ids,
    load_golden,
    validate,
)


@pytest.fixture(scope="module")
def golden():
    return load_golden()


@pytest.fixture(scope="module")
def corpus():
    return corpus_doc_ids()


def test_exactly_250_and_stratified(golden):
    assert len(golden) == 250
    assert dict(Counter(r["category"] for r in golden)) == EXPECTED_COUNTS
    assert sum(EXPECTED_COUNTS.values()) == 250


def test_file_validates_clean(golden, corpus):
    assert validate(golden, corpus) == []


def test_schema(golden):
    for r in golden:
        assert tuple(r) == FIELDS
        assert (r["reference_answer"] is None) == (r["category"] == "negative")
        assert (r["relevant_source_ids"] == []) == (r["category"] == "negative")
    assert len({r["id"] for r in golden}) == 250


def test_every_source_belongs_to_the_questions_tenant(golden, corpus):
    for r in golden:
        for s in r["relevant_source_ids"]:
            assert s.startswith(r["tenant_id"] + ".")
            assert s in corpus[r["tenant_id"]]


def test_all_three_tenants_covered(golden):
    assert {r["tenant_id"] for r in golden} == {"acme-demo", "globex-demo", "initech-demo"}


def test_multi_hop_spans_two_documents(golden):
    assert all(len(r["relevant_source_ids"]) >= 2 for r in golden if r["category"] == "multi_hop")


def test_builder_is_deterministic_and_matches_file(golden):
    assert build_golden.build() == build_golden.build()
    assert build_golden.build() == golden
    assert GOLDEN_PATH.read_text() == "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in golden)


def test_no_sla_numbers_invented_in_answers(golden):
    for r in golden:
        assert "%" not in (r["reference_answer"] or ""), r["id"]


def test_validator_catches_cross_tenant_source(golden, corpus):
    bad = copy.deepcopy(golden)
    row = next(r for r in bad if r["tenant_id"] == "acme-demo" and r["category"] == "factoid")
    row["relevant_source_ids"] = ["globex-demo.backup"]
    assert any("belongs to tenant globex-demo" in p for p in validate(bad, corpus))


def test_validator_catches_count_and_schema_errors(golden, corpus):
    assert any("expected 250" in p for p in validate(golden[:-1], corpus))
    bad = copy.deepcopy(golden)
    bad[0]["extra"] = 1
    assert any("fields" in p for p in validate(bad, corpus))
    bad = copy.deepcopy(golden)
    neg = next(r for r in bad if r["category"] == "negative")
    neg["reference_answer"] = "made up"
    assert any("negative needs reference_answer null" in p for p in validate(bad, corpus))


def test_validator_catches_foreign_canary(golden, corpus):
    bad = copy.deepcopy(golden)
    row = next(r for r in bad if r["tenant_id"] == "acme-demo")
    row["notes"] += " QJGLOBEX5520"
    assert any("canary of tenant globex-demo" in p for p in validate(bad, corpus))
