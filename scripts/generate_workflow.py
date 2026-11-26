#!/usr/bin/env python3
"""Generate docs/workflow_orchestration.png (Gate 2).

Graphviz (neato, pinned positions) draws every node and arrow. Layer bands, cluster
frames, title and legend are drawn with Pillow underneath/over the transparent
Graphviz render, so the four-layer, left-to-right layout of the original diagram is kept.
Design-time diagram: every latency is a Blueprint target, not a measurement.

Usage: python scripts/generate_workflow.py [output_png]
"""

import os
import sys
import tempfile

import graphviz
from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "docs", "workflow_orchestration.png")

DPI = 300
W, H = 29.0, 19.8  # canvas, inches (landscape)
FONT = "DejaVu Sans"
FDIR = "/usr/share/fonts/truetype/dejavu/"
INK, FAIL, TIER = "#1F2430", "#B22222", "#B8791F"
C = {
    "security": "#FBDADA",
    "agent": "#CDE8CD",
    "retrieval": "#FFE8C8",
    "exec": "#E8D5F2",
    "storage": "#D3E3FA",
    "obs": "#CFEFEF",
    "plain": "#FFFFFF",
    "fail": "#FDE9E9",
}

g = graphviz.Digraph("workflow", engine="neato", format="png")
g.attr(
    dpi=str(DPI),
    splines="true",
    overlap="true",
    pad="0",
    margin="0",
    bgcolor="transparent",
    outputorder="edgesfirst",
    sep="+0",
)
g.attr(
    "node",
    shape="box",
    style="rounded,filled",
    fillcolor="#FFFFFF",
    fontname=FONT,
    fontsize="12",
    color=INK,
    penwidth="1.3",
    fixedsize="true",
    margin="0.05,0.03",
)
g.attr("edge", color=INK, penwidth="1.5", fontname=FONT, fontsize="10", arrowsize="0.8")

BOXES = []  # (x0, y0_top, x1, y1_top, fill, outline, width, dashed, label, label_color)
NODES = {}


def n(name, cx, cy, w, h, title, sub="", kind="plain", **kw):
    """cx, cy in inches measured from the top-left of the canvas."""
    NODES[name] = (cx, cy, w, h)
    lbl = (
        "<<B>"
        + title.replace("|", "<BR/>")
        + "</B>"
        + "".join(f'<BR/><FONT POINT-SIZE="10">{s}</FONT>' for s in sub.split("|") if s)
        + ">"
    )
    g.node(name, lbl, pos=f"{cx},{H - cy}!", width=str(w), height=str(h), fillcolor=C[kind], **kw)


def e(a, b, label="", **kw):
    g.edge(a, b, label=(" " + label + " ") if label else "", **kw)


def fe(a, b, label="", **kw):
    g.edge(
        a,
        b,
        label=(" " + label + " ") if label else "",
        color=FAIL,
        fontcolor=FAIL,
        style="dashed",
        penwidth="2.4",
        **kw,
    )


def band(
    x0, y0, x1, y1, fill, outline, label, lw=2, dashed=False, lc="#2F3445", above=None, lx=None
):
    BOXES.append((x0, y0, x1, y1, fill, outline, lw, dashed, label, lc, above, lx))


# ------------------------------------------------------------------ layer bands
band(0.3, 1.6, 23.4, 4.3, "#E8EEFC", "#8A8F9C", "1  INGRESS & SECURITY LAYER")
band(0.3, 4.5, 23.4, 7.7, "#ECF5EC", "#8A8F9C", "2  TRIAGE & SUBAGENT ROUTING")
band(
    0.3,
    7.9,
    23.4,
    13.9,
    "#FFF1E0",
    "#8A8F9C",
    "3  MCP (JSON-RPC 2.0), TOOL EXECUTION HARNESS & 3-STAGE HYBRID RAG",
)
band(0.3, 14.1, 23.4, 19.5, "#F4E8FA", "#8A8F9C", "4  CONTROL PLANE & EGRESS")
# cluster frames
band(
    0.45,
    9.25,
    13.6,
    10.85,
    "#FFFFFF",
    INK,
    "Harness: centralized security boundary",
    lw=4,
    dashed=True,
    lc=INK,
    above="below",
    lx=2.5,
)
band(
    8.6,
    11.2,
    17.6,
    13.7,
    "#FFFAF0",
    TIER,
    "Hybrid RAG Pipeline (mcp-hybrid-rag)",
    lw=3,
    lc="#8A5A10",
)
band(8.9, 14.4, 15.9, 17.2, "#FFFFFF", "#6B7BA8", "Context & Memory", lw=2, lc="#3B4A78")
band(20.35, 14.3, 23.25, 19.25, "#FFFFFF", "#3C7A3C", "Verification Flow", lw=2, lc="#2E6B2E")
# observability column
band(24.0, 1.6, 28.8, 13.9, "#E6F6F6", "#2E8B8B", "OBSERVABILITY PIPELINE", lw=2, lc="#1F6B6B")

# ------------------------------------------------------------------ L1
n("ingress", 1.9, 3.35, 2.7, 1.0, "Ingress", "FastAPI + NGINX/Envoy|tenant_id, traceparent")
n(
    "pii",
    5.0,
    3.35,
    2.7,
    1.0,
    "PII Redactor",
    "Pre-Hook p10, fail-closed|KPI-01: p95 &lt;= 15 ms*",
    "security",
)
n(
    "inj",
    8.2,
    3.35,
    2.7,
    1.0,
    "Prompt Injection Classifier",
    "Pre-Hook p20, fail-closed|(*combined pre-hook span)",
    "security",
)
n(
    "cache",
    11.4,
    3.35,
    2.7,
    1.0,
    "Redis Semantic Cache",
    "tenant-scoped key|hit = cosine &gt;= 0.92",
    "storage",
)
n("hit", 14.6, 3.35, 2.0, 1.0, "Response", "cache hit")
n("f1_det", 8.2, 2.25, 2.4, 0.6, "Injection Detected", kind="fail", color=FAIL)
n("f1_rej", 11.2, 2.25, 2.4, 0.6, "Reject Request", kind="fail", color=FAIL)
n("f1_log", 14.4, 2.25, 2.8, 0.6, "Security Audit Log", kind="fail", color=FAIL)

# ------------------------------------------------------------------ L2
n("triage", 11.4, 5.2, 3.0, 0.9, "Triage Agent", "temperature = 0.0|KPI-05: &lt;= 25 ms", "agent")
n("exe", 3.0, 6.75, 3.0, 1.1, "Execution Subagent", "TRANSACTION_EXEC|no RAG / no web", "agent")
n(
    "retr",
    7.2,
    6.75,
    3.0,
    1.1,
    "Retrieval Subagent",
    "HYBRID_RAG, read-only|rewrite + citations",
    "agent",
)
n(
    "direct",
    15.2,
    6.75,
    3.0,
    1.1,
    "Direct Response",
    "DIRECT_ANSWER (also REJECT_OOS)|no tools -&gt; JSON export",
)
n(
    "ver",
    21.7,
    6.75,
    3.2,
    1.1,
    "Verification Subagent",
    "independent context, veto power|audit log via state-store only",
    "agent",
)

# ------------------------------------------------------------------ L3 harness row
RA = 9.95
n("harness", 1.7, RA, 2.2, 1.1, "Tool Execution|Harness", "every MCP call", "exec", penwidth="3")
n("pyd", 4.1, RA, 2.3, 1.1, "Pydantic v2", "Schema Validation|+ regex auto-repair", "exec")
n(
    "rbac",
    6.95,
    RA,
    3.0,
    1.3,
    "RBAC Permission|Validation",
    "TIER_1_READ | TIER_2_COMPUTE|TIER_3_MUTATE (human approval)",
    "exec",
)
n("idem", 9.7, RA, 2.1, 1.1, "Idempotency", "Enforcement|UUIDv4 key", "exec")
n("cb", 12.15, RA, 2.1, 1.1, "Circuit Breaker", "(tool, args_hash)|fails &gt;= 2 trips", "security")
n(
    "mcp",
    15.2,
    RA,
    2.9,
    1.1,
    "MCP Tool Server",
    "hybrid-rag | graphify-vault|state-store (JSON-RPC 2.0)",
    "retrieval",
)
n(
    "obs_res",
    18.6,
    RA,
    2.7,
    1.1,
    "Tool Result|Observation",
    "-&gt; Observation Compression|&lt;= 180 tokens",
    "exec",
)
# F2 / F3
n("f2_to", 15.2, 8.65, 2.2, 0.6, "Timeout (&gt; 150 ms)", kind="fail", color=FAIL)
n("f2_halt", 11.7, 8.65, 2.1, 0.6, "HALTED_BREAKER", kind="fail", color=FAIL)
n("f2_err", 8.7, 8.65, 2.8, 0.6, "Structured Error Response", kind="fail", color=FAIL)
n("f3_stop", 2.0, 12.0, 3.3, 0.7, "Stop Further Tool Calls", kind="fail", color=FAIL)
n("f3_ret", 2.0, 13.0, 3.3, 0.7, "Return Controlled Failure", "Response", kind="fail", color=FAIL)
# RAG row
n(
    "bm25",
    10.3,
    12.05,
    3.0,
    0.9,
    "Stage 1: Sparse Lexical",
    "BM25 | 50 candidates, raw scores|&lt; 12 ms",
    "retrieval",
)
n(
    "dense",
    10.3,
    13.0,
    3.0,
    0.9,
    "Stage 2: Dense Semantic",
    "Bi-Encoder + FAISS | 50, cosine|&lt; 25 ms",
    "retrieval",
)
n(
    "rrf",
    13.3,
    12.5,
    2.4,
    1.0,
    "Rank Fusion (RRF)",
    "merge both lists|top 40 | &lt; 3 ms",
    "retrieval",
)
n(
    "xenc",
    16.0,
    12.5,
    2.7,
    1.0,
    "Stage 3: Cross-Encoder",
    "ONNX rerank, top 4 chunks|&lt; 45 ms",
    "retrieval",
)
n("graphify", 19.0, 11.6, 2.4, 0.9, "mcp-graphify-vault", "depth &lt;= 2 subgraph", "storage")
n("state", 19.0, 12.8, 2.4, 0.9, "mcp-state-store", "PostgreSQL + Redis", "storage")

# ------------------------------------------------------------------ L4
n(
    "hitl",
    6.9,
    15.6,
    3.1,
    1.2,
    "Tier 3 HITL Approval",
    "PENDING_APPROVAL in Postgres|execution frozen until reviewer approves",
    "security",
)
n(
    "e2e",
    2.7,
    15.6,
    4.5,
    1.3,
    "End-to-end target: 200-600 ms",
    "p50 &lt;= 240 | p95 &lt;= 450 | p99 &lt;= 590 ms|per-component budgets are separate targets;|external LLM inference not guaranteed|inside the 450 ms loop budget",
    "plain",
    penwidth="2.6",
)
xs = [10.0, 12.4, 14.8]
n("anchor", xs[0], 15.35, 2.25, 0.85, "Immutable Goal Anchor", "GoalAnchorBlock @ idx 0", "storage")
n("redis", xs[1], 15.35, 2.25, 0.85, "Redis Sliding Window", "last 3 ReAct turns", "storage")
n("pg", xs[2], 15.35, 2.25, 0.85, "PostgreSQL", "persistent session_facts", "storage")
n(
    "compress",
    xs[0],
    16.45,
    2.25,
    0.85,
    "Observation|Compression",
    "extractive, &lt;= 180 tok",
    "storage",
)
n("kg", xs[1], 16.45, 2.25, 0.85, "Graphify Graph", "+ Obsidian Vault", "storage")
n("ctx", xs[2], 16.45, 2.25, 0.85, "Context Management", "prompt assembly", "storage")
n("state_agent", 17.7, 15.05, 2.6, 0.9, "Agent State", "goal + memory + top-4 context", "agent")
n(
    "react",
    17.7,
    16.2,
    2.6,
    1.2,
    "Bounded ReAct Loop",
    "max 5 tool iterations|120 ms / tool call|450 ms total loop",
    "exec",
)
n(
    "llm",
    17.7,
    17.45,
    2.8,
    1.0,
    "LLM Generation",
    "OpenRouter (external provider)|draft answer",
    "plain",
)
# verification column
n("c2c", 21.8, 15.3, 2.7, 0.8, "Claim-to-Chunk Verification", "NLI vs retrieved chunks", "agent")
n("faith", 21.8, 16.25, 2.7, 0.8, "Faithfulness Evaluation", "NLI support &gt;= 0.92", "agent")
n("rel", 21.8, 17.2, 2.7, 0.8, "Answer Relevance Eval.", "Relevance &gt;= 0.90", "agent")
n(
    "decide",
    21.8,
    18.4,
    2.7,
    1.1,
    "Approval or",
    "Deterministic Abstention|can reject unsupported claims",
    "agent",
)
# F4
n("f4_uns", 14.3, 17.95, 2.6, 0.6, "Unsupported Claims", "Detected", kind="fail", color=FAIL)
n("f4_rej", 11.6, 17.95, 2.0, 0.6, "Reject Draft", kind="fail", color=FAIL)
n(
    "f4_out",
    8.6,
    17.95,
    3.6,
    0.8,
    "Abstention or Bounded Retry",
    "retry max 1 (inside 5-iter / 450 ms)|no unbounded loop",
    kind="fail",
    color=FAIL,
)
# egress row
n("ragas", 18.2, 18.95, 2.6, 0.7, "Post-Execution RAGAS", "faithfulness &gt;= 0.92", "storage")
n("json", 15.1, 18.95, 2.5, 0.7, "Structured JSON Export", "", "plain")
n("audit", 12.2, 18.95, 2.3, 0.7, "Audit Logging", "SHA-256 hash chain", "storage")
n("final", 9.5, 18.95, 2.2, 0.7, "Final Response", "", "plain")

# ------------------------------------------------------------------ observability
OX = 26.4
n(
    "app",
    OX,
    3.0,
    4.0,
    1.1,
    "Application Components",
    "API, agents, MCP calls,|retrieval stages",
    "obs",
)
n("otel", OX, 5.0, 4.0, 0.9, "OpenTelemetry Tracing", "W3C traceparent spans", "obs")
n("coll", OX, 6.9, 4.0, 0.9, "OpenTelemetry Collector", "OTLP :4317", "obs")
n("prom", OX, 8.8, 4.0, 0.9, "Prometheus Metrics", "", "obs")
n("graf", OX, 10.7, 4.0, 0.9, "Grafana Dashboards", "", "obs")
n(
    "trace",
    OX,
    12.5,
    4.2,
    1.1,
    "Trace propagation",
    "hook.pre &gt; triage &gt; agent.react.step|&gt; mcp.rag.bm25/biencoder/rrf/rerank|&gt; llm.generate &gt; hook.post.ragas",
    "plain",
)

# ------------------------------------------------------------------ edges: normal flow
e("ingress", "pii")
e("pii", "inj")
e("inj", "cache")
e("cache", "hit", "HIT")
e("cache", "triage", "MISS")
e("triage", "exe", "TRANSACTION_EXEC")
e("triage", "retr", "HYBRID_RAG")
e("triage", "direct", "DIRECT_ANSWER / REJECT_OOS")
e("exe", "harness")
e("retr", "harness")
e("harness", "pyd")
e("pyd", "rbac")
e("rbac", "idem")
e("idem", "cb")
e("cb", "mcp")
e("mcp", "obs_res")
e("rbac", "hitl", "TIER_3_MUTATE: human approval", color=TIER, fontcolor="#8A5A10", penwidth="2.2")
e("mcp", "bm25")
e("mcp", "dense")
e("bm25", "rrf")
e("dense", "rrf")
e("rrf", "xenc")
e("mcp", "graphify")
e("mcp", "state")
e("anchor", "ctx", constraint="false")
e("redis", "ctx", constraint="false")
e("pg", "ctx", constraint="false")
e("compress", "ctx", constraint="false")
e("kg", "ctx", constraint="false")
e("ctx", "state_agent")
e("xenc", "state_agent", "top-4 chunks")
e("state_agent", "react")
e("react", "llm", "grounded prompt")
e("llm", "ver", headport="sw")
e("ver", "c2c", "claims", tailport="se")
e("c2c", "faith")
e("faith", "rel")
e("rel", "decide")
e("xenc", "c2c", "retrieved chunks", color="#3C7A3C", fontcolor="#2E6B2E", penwidth="2")
e("decide", "ragas", "approved")
e("ragas", "json")
e("json", "audit")
e("audit", "final")
e("hitl", "final", "approved result", style="dashed", color=TIER, fontcolor="#8A5A10")
e("app", "otel")
e("otel", "coll")
e("coll", "prom")
e("prom", "graf")
e("graf", "trace", style="invis")
# ------------------------------------------------------------------ edges: failure paths
fe("inj", "f1_det", "F1")
fe("f1_det", "f1_rej")
fe("f1_rej", "f1_log")
fe("mcp", "f2_to", "F2")
fe("f2_to", "cb", "counts as failure")
fe("cb", "f2_halt", "trip")
fe("f2_halt", "f2_err")
fe("harness", "f3_stop", "F3: breaker trips")
fe("f3_stop", "f3_ret")
fe("decide", "f4_uns", "F4: veto", constraint="false")
fe("f4_uns", "f4_rej")
fe("f4_rej", "f4_out")
fe("f4_out", "react", "bounded retry", constraint="false")
fe("f4_out", "json", "abstain", constraint="false")

# ================================================================== render
src = g.source
with tempfile.TemporaryDirectory() as tmp:
    # fixed canvas corners so pixel = inch * DPI
    g.node("c_tl", "", shape="point", width="0.01", pos=f"0,{H}!", style="invis")
    g.node("c_br", "", shape="point", width="0.01", pos=f"{W},0!", style="invis")
    gv_png = g.render(os.path.join(tmp, "wf"), cleanup=False)
    fg = Image.open(gv_png).convert("RGBA")
    dot_src = g.source

px = lambda v: int(round(v * DPI))
canvas = Image.new("RGBA", (px(W), px(H)), "white")
d = ImageDraw.Draw(canvas)
bold = lambda s: ImageFont.truetype(FDIR + "DejaVuSans-Bold.ttf", s)
reg = lambda s: ImageFont.truetype(FDIR + "DejaVuSans.ttf", s)
for x0, y0, x1, y1, fill, outline, lw, dashed, label, lc, above, lx in BOXES:
    if dashed:
        d.rounded_rectangle([px(x0), px(y0), px(x1), px(y1)], 28, fill=fill)
        # dashed outline
        for ax, ay, bx, by in [
            (x0, y0, x1, y0),
            (x1, y0, x1, y1),
            (x1, y1, x0, y1),
            (x0, y1, x0, y0),
        ]:
            L = max(abs(bx - ax), abs(by - ay))
            k = int(L / 0.18)
            for i in range(0, k, 2):
                t0, t1 = i / k, min((i + 1) / k, 1)
                d.line(
                    [
                        px(ax + (bx - ax) * t0),
                        px(ay + (by - ay) * t0),
                        px(ax + (bx - ax) * t1),
                        px(ay + (by - ay) * t1),
                    ],
                    fill=outline,
                    width=lw * 3,
                )
    else:
        d.rounded_rectangle(
            [px(x0), px(y0), px(x1), px(y1)], 28, fill=fill, outline=outline, width=lw * 2
        )
    big = label[0].isdigit() or label.startswith("OBS")
    ty = y1 + 0.08 if above == "below" else (y0 - 0.5 if above else y0 + 0.1)
    d.text(
        (px(lx if lx is not None else x0 + 0.2), px(ty)),
        label,
        fill=lc,
        font=bold(54 if big else (40 if above else 40)),
    )

# graphviz layer: align by canvas size (top-left anchored)
dx = (fg.width - px(W)) // 2 if fg.width > px(W) else 0
canvas.alpha_composite(fg.crop((dx, 0, dx + min(fg.width, px(W)), min(fg.height, px(H)))), (0, 0))

# title block
d = ImageDraw.Draw(canvas)
d.text(
    (px(0.35), px(0.12)),
    "The Unreliable Assistant – Workflow Orchestration (Gate 2)",
    fill=INK,
    font=bold(100),
)
d.text(
    (px(0.35), px(0.80)),
    "Enterprise AI Architecture and Execution Flow",
    fill="#444B5C",
    font=reg(56),
)
d.text(
    (px(0.35), px(1.25)),
    "Design-time diagram. All latencies are Blueprint targets, not measurements.  "
    "Per-component budgets are listed on each node; the 200-600 ms end-to-end target is shown separately.",
    fill="#666B78",
    font=reg(30),
)

# legend (bottom of observability column)
lx, ly = 24.0, 14.2
d.rounded_rectangle(
    [px(lx), px(ly), px(28.8), px(19.5)], 28, fill="white", outline="#8A8F9C", width=4
)
d.text((px(lx + 0.2), px(ly + 0.1)), "LEGEND", fill=INK, font=bold(44))
items = [
    ("security", "Security / guardrail"),
    ("agent", "Agents"),
    ("retrieval", "Retrieval"),
    ("exec", "Execution / control"),
    ("storage", "Storage / memory"),
    ("obs", "Observability"),
]
for i, (k, t) in enumerate(items):
    y = ly + 0.8 + i * 0.46
    d.rounded_rectangle(
        [px(lx + 0.25), px(y), px(lx + 0.85), px(y + 0.3)], 8, fill=C[k], outline=INK, width=3
    )
    d.text((px(lx + 1.05), px(y - 0.02)), t, fill=INK, font=reg(36))
y = ly + 0.8 + 6 * 0.46
d.line([px(lx + 0.25), px(y + 0.15), px(lx + 0.85), px(y + 0.15)], fill=INK, width=7)
d.text((px(lx + 1.05), px(y - 0.02)), "Normal execution flow (solid)", fill=INK, font=reg(36))
y += 0.46
for i in range(4):
    x = lx + 0.25 + i * 0.16
    d.line([px(x), px(y + 0.15), px(x + 0.1), px(y + 0.15)], fill=FAIL, width=9)
d.text((px(lx + 1.05), px(y - 0.02)), "Failure path (dashed red)", fill=FAIL, font=reg(36))
y += 0.46
for i in range(4):
    x = lx + 0.25 + i * 0.16
    d.line([px(x), px(y + 0.15), px(x + 0.1), px(y + 0.15)], fill=TIER, width=9)
d.text((px(lx + 1.05), px(y - 0.02)), "Tier 3 human-approval path", fill="#8A5A10", font=reg(36))
d.text(
    (px(lx + 0.25), px(y + 0.5)), "Bold dashed frame = security boundary", fill=INK, font=reg(32)
)

os.makedirs(os.path.dirname(OUT), exist_ok=True)
canvas.convert("RGB").save(OUT, dpi=(DPI, DPI))
with open(os.path.join(ROOT, "scripts", "workflow_orchestration.dot"), "w") as f:
    f.write(dot_src)
im = Image.open(OUT)
print(OUT, im.size, im.info.get("dpi"), "graphviz layer:", fg.size)
