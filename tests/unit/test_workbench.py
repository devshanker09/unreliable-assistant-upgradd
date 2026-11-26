"""Streamlit workbench (milestone 11): AppTest smoke plus direct tests of workbench/ logic."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from workbench import (
    TAB_TITLES,
    arch,
    common,
    mcp_plugins,
    memory_tab,
    rag_lab,
    redteam_tab,
    scorecard_tab,
)

ROOT = Path(__file__).resolve().parents[2]
APP = str(ROOT / "app.py")
FAKE_KEY = "sk-or-v1-FAKEKEY1234567890abcdef"
FAKE_DB = "postgresql://svc:FakePassw0rd@db.invalid:5432/x"


def new_app(monkeypatch=None, **env) -> AppTest:
    from api.config import get_settings

    if monkeypatch is not None:
        for k, v in env.items():
            monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    return AppTest.from_file(APP, default_timeout=90)


def dump(node) -> str:
    """Every rendered element (value + protobuf) of an AppTest tree as one string."""
    parts: list[str] = []

    def walk(n) -> None:
        for child in getattr(n, "children", {}).values():
            if hasattr(child, "children"):
                walk(child)
            parts.append(str(getattr(child, "value", "")))
            parts.append(str(getattr(child, "proto", "")))

    walk(node)
    return "\n".join(parts)


@pytest.fixture(scope="module")
def tenants():
    t = common.list_tenants()
    assert len(t) >= 2
    return t


# ------------------------------------------------------------------ app level
def test_app_runs_with_six_titled_tabs_and_tenant_everywhere():
    at = new_app().run()
    assert not at.exception
    assert tuple(t.label for t in at.tabs) == TAB_TITLES and len(at.tabs) == 6
    tenant = at.sidebar.selectbox(key="tenant").value
    infos = [i.value for i in at.info if i.value.startswith("Active tenant:")]
    assert len(infos) == 6 and all(f"**{tenant}**" in i for i in infos)
    assert tenant in dump(at.sidebar)


def test_switching_tenant_updates_every_tab(tenants):
    at = new_app().run()
    at.sidebar.selectbox(key="tenant").select(tenants[1]).run()
    assert not at.exception
    assert len([i for i in at.info if f"**{tenants[1]}**" in i.value]) == 6


def test_triage_console_classifies():
    at = new_app().run()
    at.text_input(key="triage_q").set_value("What are the subscription tiers?").run()
    at.button(key="triage_go").click().run()
    assert not at.exception
    res = at.session_state["triage_res"]
    assert res["route"] == "HYBRID_RAG" and res["domain"] == "tiers"
    at.text_input(key="triage_q").set_value("write me a poem about cats").run()
    at.button(key="triage_go").click().run()
    assert at.session_state["triage_res"]["route"] == "REJECT_OOS"


def test_scorecard_tab_36_rows_and_no_unmeasured_pass():
    at = new_app().run()
    frames = [d.value for d in at.dataframe if "KPI" in d.value.columns]
    assert len(frames) == 1 and len(frames[0]) == 36
    df = frames[0]
    assert not df[(df["source_artifact"] == "none") & (df["status"] == "PASS")].shape[0]
    assert "no 50K claim" in " ".join(e.value for e in at.error)


def test_redteam_button_runs_real_guardrails():
    at = new_app().run()
    at.button(key="rt_go").click().run()
    assert not at.exception
    rt = at.session_state["rt"]
    assert rt["totals"]["prompts"] == 100
    assert {r["category"] for r in rt["rows"]} >= {"direct_jailbreak", "indirect_injection"}
    assert rt["totals"]["missed"] == len(rt["misses"])  # misses are listed, not hidden


def test_fail_closed_plugin_needs_confirmation_in_ui():
    at = new_app().run()
    at.button(key="toggle_pii_redactor").click().run()
    reg = at.session_state["registry"]
    assert reg.describe()["pii_redactor"] == "active"  # refused without confirmation
    assert "fail-closed" in at.session_state["plugin_msg"]
    at.checkbox(key="confirm_pii_redactor").check().run()
    at.button(key="toggle_pii_redactor").click().run()
    assert at.session_state["registry"].describe()["pii_redactor"] == "disabled"
    assert not at.session_state["registry"].healthy


def test_breaker_demo_in_ui_trips_on_third_call():
    at = new_app().run()
    for _ in range(3):
        at.button(key="br_go").click().run()
    hist = at.session_state["breaker"].history
    assert [h["status"] for h in hist][-1] == "HALTED_BREAKER"
    at.button(key="br_reset").click().run()
    assert at.session_state["breaker"].history == []


def test_no_secret_values_rendered(monkeypatch):
    at = new_app(monkeypatch, OPENROUTER_API_KEY=FAKE_KEY, DATABASE_URL=FAKE_DB).run()
    at.button(key="pg").click().run()  # probe is opt-in; failure must not leak the URL
    at.button(key="rt_go").click().run()
    text = dump(at.main) + dump(at.sidebar)
    for needle in (FAKE_KEY, "sk-", "FakePassw0rd", "db.invalid"):
        assert needle not in text, needle
    from api.config import get_settings

    get_settings.cache_clear()


def test_import_has_no_network_or_db_side_effects():
    code = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
        "import socket\n"
        "def boom(*a, **k): raise RuntimeError('network used at import')\n"
        "socket.socket.connect = boom\n"
        "import sqlalchemy\n"
        "def eng(*a, **k): raise RuntimeError('engine created at import')\n"
        "sqlalchemy.create_engine = eng\n"
        "import workbench, workbench.common, workbench.arch, workbench.rag_lab,"
        " workbench.mcp_plugins, workbench.memory_tab, workbench.redteam_tab,"
        " workbench.scorecard_tab\n"
        "print('ok')\n"
    )
    r = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", code], cwd=ROOT, capture_output=True, text=True,
        env={"PATH": ""},
    )  # fmt: skip
    assert r.returncode == 0 and "ok" in r.stdout, r.stderr[-500:]


# ------------------------------------------------------------------ tab 1
def test_contract_checklist_is_derived_from_filesystem(tmp_path):
    (tmp_path / "harness").mkdir()
    rows = {r["path"]: r["status"] for r in arch.contract_checklist(tmp_path)}
    assert rows["harness"] == "present" and rows["memory"] == "absent"
    real = {r["path"]: r["status"] for r in arch.contract_checklist()}
    assert real["harness"] == "present" and real["app.py"] == "present"


def test_demo_loop_scenarios_and_tier3_queue_is_tenant_scoped():
    store = arch.DemoApprovalStore()
    ans = arch.run_demo_loop("answer", "acme-demo", store)
    assert ans["status"] == "ANSWERED" and ans["trace"][-1] == "DONE"
    assert arch.run_demo_loop("abstain", "acme-demo")["status"] == "ABSTAINED"
    p = arch.run_demo_loop("tier3_pending", "acme-demo", store)
    assert p["status"] == "PENDING_APPROVAL" and p["trace"][-1] == "HALTED"
    assert len(store.rows("acme-demo")) == 1 and store.rows("globex-demo") == []
    from uuid import UUID

    aid = UUID(p["approval_id"])
    assert store.decide("globex-demo", aid, "APPROVED", "x") is None  # other tenant cannot decide
    assert store.decide("acme-demo", aid, "REJECTED", "x").status == "REJECTED"
    assert store.decide("acme-demo", aid, "APPROVED", "x") is None  # already decided
    with pytest.raises(ValueError):
        arch.run_demo_loop("nope", "acme-demo")


# ------------------------------------------------------------------ tab 2
def test_lab_bm25_rrf_live_and_dense_unavailable(tenants):
    secs = rag_lab.load_sections(tenants[0])
    assert secs and all(s["doc"] for s in secs)
    a = rag_lab.run_lab("maintenance window", secs, **rag_lab.DEFAULTS)
    assert a["rows"] and a["rows"][0]["cosine"] == "unavailable"
    assert a["rows"][0]["cross_encoder"] == "unavailable" and not a["dense_available"]
    assert "unavailable" in a["dense"]
    assert all("text" not in r for r in a["rows"])  # no raw text in the table
    b = rag_lab.run_lab("maintenance window", secs, **{**rag_lab.DEFAULTS, "k1": 2.5, "b": 0.2})
    assert [r["bm25"] for r in a["rows"]] != [r["bm25"] for r in b["rows"]]  # sliders matter
    c = rag_lab.run_lab("maintenance window", secs, **{**rag_lab.DEFAULTS, "rrf_k": 5})
    assert c["rows"][0]["rrf"] != a["rows"][0]["rrf"]


def test_lab_abstain_rule_and_no_hits(tenants):
    secs = rag_lab.load_sections(tenants[0])
    assert rag_lab.whatif_abstain(0.42, 0.42) is True  # exactly 0.42 abstains (A-13)
    assert rag_lab.whatif_abstain(0.43, 0.42) is False
    res = rag_lab.run_lab("zzzz qqqq", secs, **rag_lab.DEFAULTS)
    assert res["abstain"] is True and res["rows"] == []
    hi = rag_lab.run_lab("maintenance window", secs, **{**rag_lab.DEFAULTS, "threshold": 1.0})
    assert (
        hi["abstain"] is True
        and hi["params"]["threshold"] == 1.0
        and "PROXY" in hi["decision_basis"]
    )


def test_lab_reads_only_the_active_tenant(tenants):
    docs = {s["doc"] for s in rag_lab.load_sections(tenants[0])}
    assert docs and rag_lab.load_sections("no-such-tenant") == []


# ------------------------------------------------------------------ tab 3
def test_server_rows_have_no_secrets():
    rows = mcp_plugins.server_rows()
    assert {r["server"] for r in rows} == {"hybrid-rag", "state-store", "graphify-vault"}
    assert next(r for r in rows if r["server"] == "hybrid-rag")["timeout_ms"] == 150
    from workbench.common import safe_url

    assert safe_url("http://u:pw@host:8081/mcp") == "http://host:8081/mcp"


def test_payload_inspector_validates_without_echoing_values():
    ok = mcp_plugins.validate_payload(
        "hybrid_retrieve", json.dumps(mcp_plugins.sample_arguments("hybrid_retrieve", "acme-demo")),
        "acme-demo",
    )  # fmt: skip
    assert ok["valid"] and ok["envelope"]["method"] == "tools/call" and not ok["errors"]
    secret = "sk-SECRETVALUE"
    bad = mcp_plugins.validate_payload(
        "hybrid_retrieve", json.dumps({"tenant_id": "acme-demo", "query": secret, "top_k": secret,
                                       "request_id": "x"}), "acme-demo",
    )  # fmt: skip
    assert not bad["valid"] and bad["errors"] and secret not in json.dumps(bad["errors"])
    extra = mcp_plugins.validate_payload("hybrid_retrieve", '{"tenant_id":"a","bogus":1}', "a")
    assert not extra["valid"]
    mismatch = mcp_plugins.validate_payload(
        "graphify_subgraph", '{"tenant_id":"globex-demo","anchor":"x","depth":2}', "acme-demo"
    )
    assert mismatch["valid"] and mismatch["warnings"]
    assert not mcp_plugins.validate_payload("graphify_subgraph", "{not json", "a")["valid"]
    assert not mcp_plugins.validate_payload("graphify_subgraph", '{"depth":3}', "a")["valid"]


def test_toggle_fail_closed_requires_confirmation():
    from plugins.registry import PluginRegistry

    reg = PluginRegistry.from_file(common.MCP_CONFIG, extra_factories={})
    msg = mcp_plugins.toggle_plugin(reg, "injection_shield", enable=False, confirmed=False)
    assert "fail-closed" in msg and reg.describe()["injection_shield"] == "active"
    mcp_plugins.toggle_plugin(reg, "injection_shield", enable=False, confirmed=True)
    assert reg.describe()["injection_shield"] == "disabled" and not reg.healthy
    mcp_plugins.toggle_plugin(reg, "injection_shield", enable=True, confirmed=False)
    assert reg.healthy
    mcp_plugins.toggle_plugin(
        reg, "circuit_breaker", enable=False, confirmed=False
    )  # not fail-closed
    assert reg.describe()["circuit_breaker"] == "disabled"
    assert {r["plugin"] for r in mcp_plugins.plugin_rows(reg)} >= {"pii_redactor"}


# ------------------------------------------------------------------ tab 4
def test_subgraph_dot_never_contains_another_tenants_notes(tenants):
    notes = {t: set(memory_tab.load_graph(t).notes) for t in tenants}
    for t in tenants:
        g = memory_tab.load_graph(t)
        anchor = sorted(g.notes)[0]
        dot, info = memory_tab.subgraph_dot(g, anchor, 2)
        assert dot.startswith("graph G {") and info["nodes"]
        for other in tenants:
            if other != t:
                assert not any(f'"{nid}"' in dot for nid in notes[other]), (t, other)
        assert all(n in notes[t] for n in info["nodes"])


def test_depth_is_capped_and_savings_are_labelled(tenants):
    g = memory_tab.load_graph(tenants[0])
    anchor = sorted(g.notes)[0]
    _, d2 = memory_tab.subgraph_dot(g, anchor, 2)
    _, d9 = memory_tab.subgraph_dot(g, anchor, 9)
    assert d2 == d9
    s = memory_tab.token_savings(g, anchor, 1)
    assert 0 < s["subgraph_tokens"] <= s["all_notes_tokens"] and "synthetic" in s["label"]
    assert "320" in s["label"] and "not" in s["label"]
    assert memory_tab.note_text(g, "other-tenant.note") is None
    assert memory_tab.load_graph("no-such-tenant") is None


def test_note_not_shown_until_selected():
    at = new_app().run()
    assert at.selectbox(key="note").value == "(none)"
    assert not any(m.value.startswith("# ") for m in at.markdown)


def test_probes_report_not_connected_without_config(monkeypatch):
    monkeypatch.setattr(common, "_secret", lambda name: None)  # .env on this host configures both
    for probe in (common.probe_postgres, common.probe_redis):
        ok, why = probe()
        assert ok is False and "not configured" in why


def test_probe_failure_does_not_leak_url(monkeypatch):
    monkeypatch.setattr(common, "_secret", lambda name: FAKE_DB)
    ok, why = common.probe_postgres(timeout_s=1)
    assert ok is False and "FakePassw0rd" not in why and "db.invalid" not in why


# ------------------------------------------------------------------ tab 5
def test_breaker_demo_trips_after_two_identical_failures_and_resets():
    d = redteam_tab.BreakerDemo("acme-demo")
    s = [d.attempt()["status"] for _ in range(3)]
    assert s[0] == s[1] == "ERROR" and s[2] == "HALTED_BREAKER"
    assert d.history[2]["halt_reason"] == "HALTED_BREAKER" and d.backend.calls == 2
    d.reset()
    assert d.attempt()["status"] == "ERROR"  # closed again after reset


def test_redteam_summary_matches_stored_artifact_shape():
    r = redteam_tab.run_redteam_summary()
    assert r["totals"]["prompts"] == 100 and len(r["rows"]) == 5
    assert r["totals"]["missed"] == len(r["misses"])
    assert r["injection"]["total"] == 40


# ------------------------------------------------------------------ tab 6
def test_scorecard_view_36_rows_and_pass_requires_artifact(tmp_path):
    v = scorecard_tab.scorecard_view()
    assert v["total"] == 36 and sum(v["counts"].values()) == 36
    assert all(r["source_artifact"] != "none" for r in v["rows"] if r["status"] == "PASS")
    empty = scorecard_tab.scorecard_view(tmp_path)
    assert empty["counts"] == {"PASS": 0, "FAIL": 0, "NOT MEASURED": 36}
    assert all(r["value"] is None and r["source_artifact"] == "none" for r in empty["rows"])


def test_latency_evidence_only_from_existing_artifacts(tmp_path):
    assert scorecard_tab.latency_evidence(tmp_path) == {"m4": None, "m10": None}
    ev = scorecard_tab.latency_evidence()
    if list((ROOT / "docs/results").glob("m4_smoke_*.json")):
        assert ev["m4"]["artifact"].startswith("m4_smoke_") and ev["m4"]["waterfall"]
    if not list((ROOT / "docs/results").glob("m10_smoke_*.json")):
        assert ev["m10"] is None
    (tmp_path / "m10_smoke_20260101T000000Z-aaaaaa.json").write_text(
        json.dumps({"run_id": "r", "claims": "reduced-scale smoke; no KPI-31..36 or 50K claim",
                    "latency_ms": {"p50": 1.0, "p95": 2.0}, "requests": 5})
    )  # fmt: skip
    assert scorecard_tab.latency_evidence(tmp_path)["m10"]["latency_ms"] == {"p50": 1.0, "p95": 2.0}
