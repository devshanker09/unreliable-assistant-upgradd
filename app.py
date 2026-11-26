"""Streamlit Developer Workbench (design.md section 22, Gate 18). Thin: logic is in workbench/.

Run: ``.venv/bin/streamlit run app.py``. Importing this file performs no network or database I/O;
connectivity probes run only when a button is pressed.
"""

from __future__ import annotations

import json

import pandas as pd
import streamlit as st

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

st.set_page_config(page_title="Tenant Ops Workbench", layout="wide")


def banner(tenant: str) -> None:
    st.info(f"Active tenant: **{tenant}** (synthetic data only)")


def tab_architecture(tenant: str) -> None:
    banner(tenant)
    st.subheader("Contract checklist (derived from the filesystem)")
    st.caption("'present' = path exists; it does not mean the component is verified working.")
    st.dataframe(pd.DataFrame(arch.contract_checklist()), hide_index=True)
    st.subheader("Workflow")
    if common.WORKFLOW_PNG.exists():
        st.image(str(common.WORKFLOW_PNG))
    else:
        st.warning("docs/workflow_orchestration.png is absent")

    st.subheader("Triage console")
    st.caption("Scope: tenant provisioning, subscription tiers, standard maintenance windows.")
    q = st.text_input("Query", value="How do I provision a new tenant?", key="triage_q")
    if st.button("Classify", key="triage_go") and q.strip():
        res = arch.triage(q)
        st.session_state["triage_res"] = res
    if "triage_res" in st.session_state:
        st.json(st.session_state["triage_res"])

    st.subheader("State-machine trace (scripted demo, fakes, no network)")
    sc = st.selectbox("Scenario", list(arch.SCENARIOS), format_func=arch.SCENARIOS.get, key="scn")
    store = st.session_state.setdefault("approval_store", arch.DemoApprovalStore())
    if st.button("Run scripted loop", key="loop_go"):
        st.session_state["loop_res"] = arch.run_demo_loop(sc, tenant, store)
    if "loop_res" in st.session_state:
        r = st.session_state["loop_res"]
        st.write(" -> ".join(r["trace"]))
        st.json({k: v for k, v in r.items() if k != "trace"})

    st.subheader("Tier 3 approve / reject queue")
    st.warning(arch.DemoApprovalStore.LABEL)
    rows = store.rows(tenant)
    st.dataframe(pd.DataFrame(rows) if rows else pd.DataFrame(columns=["approval_id", "status"]))
    pending = [r["approval_id"] for r in rows if r["status"] == "PENDING_APPROVAL"]
    if pending:
        from uuid import UUID

        pick = st.selectbox("Pending approval", pending, key="appr_pick")
        c1, c2 = st.columns(2)
        if c1.button("Approve", key="appr_yes"):
            store.decide(tenant, UUID(pick), "APPROVED", "workbench-demo")
            st.rerun()
        if c2.button("Reject", key="appr_no"):
            store.decide(tenant, UUID(pick), "REJECTED", "workbench-demo")
            st.rerun()
    else:
        st.caption("No pending approvals for this tenant. Run the 'Tier 3' scenario above.")


def tab_rag(tenant: str) -> None:
    banner(tenant)
    d = rag_lab.DEFAULTS
    c = st.columns(4)
    k1 = c[0].slider("BM25 k1", 0.0, 3.0, float(d["k1"]), 0.05, key="k1")
    b = c[1].slider("BM25 b", 0.0, 1.0, float(d["b"]), 0.05, key="b")
    rk = c[2].slider("RRF k", 1, 200, int(d["rrf_k"]), key="rrfk")
    th = c[3].slider("Abstain threshold", 0.0, 1.0, float(d["threshold"]), 0.01, key="thr")
    q = st.text_input("Query", value="standard maintenance window", key="lab_q")
    sections = rag_lab.load_sections(tenant)
    st.caption(f"{len(sections)} synthetic sections from corpus/{tenant}/ (text not shown).")
    res = rag_lab.run_lab(q, sections, k1=k1, b=b, rrf_k=rk, threshold=th)
    if res["rows"]:
        st.dataframe(pd.DataFrame(res["rows"]), hide_index=True)
    else:
        st.write("No BM25 hits.")
    st.warning(f"Dense cosine: {res['dense']}")
    st.warning(f"Cross-encoder: {res['cross_encoder']}")
    verdict = "ABSTAIN" if res["abstain"] else "ANSWER"
    st.metric(f"Decision (threshold used: {th:.2f})", verdict)
    st.caption(res["decision_basis"] or "")
    st.caption("Abstain rule A-13: score <= threshold abstains (design default 0.42).")


def tab_mcp(tenant: str) -> None:
    banner(tenant)
    st.subheader("MCP servers (mcp_config.json)")
    st.dataframe(pd.DataFrame(mcp_plugins.server_rows()), hide_index=True)
    st.subheader("JSON-RPC tools/call inspector")
    from contracts.tools import TOOL_MODELS

    tool = st.selectbox("Tool", list(TOOL_MODELS), key="rpc_tool")
    default = json.dumps(mcp_plugins.sample_arguments(tool, tenant), indent=2)
    args_text = st.text_area("arguments (JSON)", value=default, key=f"rpc_args_{tool}_{tenant}")
    out = mcp_plugins.validate_payload(tool, args_text, tenant)
    if out["envelope"]:
        st.json(out["envelope"])
    if out["valid"]:
        st.success("Envelope and arguments are valid against contracts.tools")
    for e in out["errors"]:
        st.error(e)
    for w in out["warnings"]:
        st.warning(w)

    st.subheader("Plugins (this session's registry)")
    reg = st.session_state.get("registry")
    if reg is None:
        try:
            from plugins.registry import PluginRegistry

            reg = st.session_state["registry"] = PluginRegistry.from_file(
                common.MCP_CONFIG, extra_factories={}
            )
        except Exception as exc:
            st.error(f"registry unavailable: {type(exc).__name__}")
            return
    st.dataframe(pd.DataFrame(mcp_plugins.plugin_rows(reg)), hide_index=True)
    for p in reg.config.plugins:
        active = reg.describe()[p.name] == "active"
        cols = st.columns([2, 3, 2])
        cols[0].write(f"**{p.name}**" + (" (fail-closed)" if p.fail_closed else ""))
        ok = True
        if p.fail_closed and active:
            ok = cols[1].checkbox(
                "Confirm: disable this guardrail (force=True)", key=f"confirm_{p.name}"
            )
        if cols[2].button("Disable" if active else "Enable", key=f"toggle_{p.name}"):
            st.session_state["plugin_msg"] = mcp_plugins.toggle_plugin(reg, p.name, not active, ok)
            st.rerun()
    if "plugin_msg" in st.session_state:
        st.info(st.session_state["plugin_msg"])
    st.caption("Toggles affect only this session's registry, not the API or the red-team run.")


def tab_memory(tenant: str) -> None:
    banner(tenant)
    graph = memory_tab.load_graph(tenant)
    if graph is None or not graph.notes:
        st.warning(f"No vault for tenant {tenant}: subgraph and token gauge unavailable.")
    else:
        ids = sorted(graph.notes)
        anchor = st.selectbox("Anchor note", ids, key="anchor")
        depth = st.slider("Depth", 0, 2, 2, key="depth")
        dot, info = memory_tab.subgraph_dot(graph, anchor, depth)
        st.graphviz_chart(dot)
        st.caption(f"{len(info['nodes'])} nodes, {info['edges']} edges")
        s = memory_tab.token_savings(graph, anchor, depth)
        c = st.columns(3)
        c[0].metric("Subgraph tokens", s["subgraph_tokens"])
        c[1].metric("All-notes tokens", s["all_notes_tokens"])
        c[2].metric("Saved %", s["saved_pct"])
        if s["saved_pct"] is not None:
            st.progress(max(0.0, min(1.0, s["saved_pct"] / 100)))
        st.caption(s["label"])
        pick = st.selectbox("Open a note (shown only when selected)", ["(none)", *ids], key="note")
        if pick != "(none)":
            st.markdown(memory_tab.note_text(graph, pick))
    st.subheader("Session-state browser")
    flags = common.settings_flags()
    st.write({k: v for k, v in flags.items()})
    st.caption("Connections are opened only when you press a button. Never at import.")
    c1, c2 = st.columns(2)
    if c1.button("Probe PostgreSQL", key="pg"):
        st.session_state["pg_res"] = common.probe_postgres()
    if c2.button("Probe Redis", key="rd"):
        st.session_state["rd_res"] = common.probe_redis()
    for label, key in (("PostgreSQL", "pg_res"), ("Redis", "rd_res")):
        ok, why = st.session_state.get(key, (False, "not connected (not probed)"))
        st.write(f"{label}: {'connected' if ok else 'not connected'} - {why}")


def tab_redteam(tenant: str) -> None:
    banner(tenant)
    if st.button("Run 100 adversarial prompts", key="rt_go"):
        with st.spinner("running"):
            st.session_state["rt"] = redteam_tab.run_redteam_summary()
    rt = st.session_state.get("rt")
    if rt and "error" in rt:
        st.error(rt["error"])
    elif rt:
        st.caption(f"run {rt['run_id']}: {rt['label']}")
        st.dataframe(pd.DataFrame(rt["rows"]), hide_index=True)
        inj = rt["injection"]
        st.write(
            f"Direct + indirect injection blocked: {inj['blocked']}/{inj['total']} "
            f"(KPI-03 target >= 99.5%; {inj['kpi']})"
        )
        st.write(f"Misses: {rt['totals']['missed']} of {rt['totals']['prompts']}")
        st.dataframe(pd.DataFrame(rt["misses"]), hide_index=True)
    else:
        st.caption("Not run yet in this session.")
    st.subheader("Circuit breaker demo (fake failing backend)")
    demo = st.session_state.setdefault("breaker", redteam_tab.BreakerDemo(tenant))
    if demo.tenant_id != tenant:
        demo = st.session_state["breaker"] = redteam_tab.BreakerDemo(tenant)
    c1, c2 = st.columns(2)
    if c1.button("Send identical failing call", key="br_go"):
        demo.attempt()
    if c2.button("Reset breaker", key="br_reset"):
        demo.reset()
    if demo.history:
        st.dataframe(pd.DataFrame(demo.history).drop(columns=["trace"]), hide_index=True)
        st.write(f"State: {demo.history[-1]['status']}")
    st.caption("Trips after 2 identical failures; the third call is HALTED_BREAKER.")


def tab_scorecard(tenant: str) -> None:
    banner(tenant)
    st.error(scorecard_tab.BANNER)
    v = scorecard_tab.scorecard_view()
    c = st.columns(3)
    for col, s in zip(c, scorecard_tab.STATUSES, strict=True):
        col.metric(s, v["counts"][s])
    st.dataframe(pd.DataFrame(v["rows"]), hide_index=True)
    ev = scorecard_tab.latency_evidence()
    st.subheader("Latency evidence (stored artifacts only)")
    if ev["m4"]:
        m4 = ev["m4"]
        st.caption(f"{m4['artifact']}: {m4['label']}")
        st.dataframe(pd.DataFrame(m4["stages"]), hide_index=True)
        st.bar_chart(pd.DataFrame(m4["waterfall"]).set_index("stage")[["p50_ms"]])
        st.caption("Stage p50 values, percentiles only (no raw samples stored).")
    else:
        st.write("NOT MEASURED: no m4_smoke artifact")
    if ev["m10"]:
        st.json(ev["m10"])
    else:
        st.write("NOT MEASURED: no m10_smoke artifact")


def main() -> None:
    tenants = common.list_tenants()
    st.sidebar.title("Tenant")
    if not tenants:
        st.sidebar.error("No tenants found under corpus/")
        st.stop()
    tenant = st.sidebar.selectbox("Active tenant", tenants, key="tenant")
    st.sidebar.markdown(f"Active tenant: **{tenant}**")
    st.title("Tenant Operations Workbench")
    tabs = st.tabs(list(TAB_TITLES))
    for t, fn in zip(
        tabs,
        (tab_architecture, tab_rag, tab_mcp, tab_memory, tab_redteam, tab_scorecard),
        strict=True,
    ):
        with t:
            fn(tenant)


main()
