"""Deterministic builder for the synthetic 250-question golden dataset (design.md §15).

Questions are generated from the SYNTHETIC corpus (``corpus/generate.py`` facts, cross-checked
against the ``corpus/<tenant>/*.md`` files on disk). Every reference answer fact is verified to
occur in the cited document text, so nothing is invented. A question about a tenant only cites
that tenant's documents. No SLA numbers are authored: the corpus has none, so SLA-style questions
are Negative/Unanswerable.

Run:  python -m eval.build_golden   (rewrites eval/golden_dataset.jsonl; seeded, reproducible)
"""

from __future__ import annotations

import json
import random
import sys
from collections.abc import Callable
from pathlib import Path

from corpus.generate import SECTIONS, TENANTS, docs

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "corpus"
OUT = Path(__file__).resolve().parent / "golden_dataset.jsonl"
SEED = 9

# §15 stratification, fixed when authored (total must be exactly 250).
TARGETS = {
    "factoid": 62,
    "complex_reasoning": 63,
    "multi_hop": 50,
    "summary": 37,
    "negative": 38,
}
CATEGORY_ORDER = list(TARGETS)
ORD = ["first", "second", "third", "fourth", "fifth"]

Pool = list[dict]


class _Evidence:
    """Verifies that each fact quoted in a reference answer is present in the on-disk document."""

    def __init__(self, tid: str) -> None:
        self.tid = tid
        self._text = {p.stem: p.read_text() for p in (CORPUS / tid).glob("*.md")}

    def check(self, doc: str, *facts: str) -> list[str]:
        body = self._text[doc]
        for fact in facts:
            if fact not in body:
                raise ValueError(f"fact {fact!r} not found in {self.tid}.{doc}")
        return [f"{self.tid}.{doc}"]


def _rec(tid: str, cat: str, q: str, a: str | None, src: list[str], note: str) -> dict:
    return {
        "tenant_id": tid,
        "category": cat,
        "question": q,
        "reference_answer": a,
        "relevant_source_ids": sorted(set(src)),
        "notes": note,
    }


def _factoid(tid: str, t: dict, ev: _Evidence) -> Pool:
    p, out = t["product"], []
    d = docs(tid, t)

    def add(q: str, a: str, src: list[str], note: str) -> None:
        out.append(_rec(tid, "factoid", q, a, src, note))

    add(f"What is the standard maintenance window for {p}?", f"{t['window']}.",
        ev.check("maintenance", t["window"]), "maintenance#Standard window")
    add(f"In which region does {p} provisioning run?", f"{t['region']}.",
        ev.check("provisioning", t["region"]), "provisioning#Notes")
    add(f"How long are {p} backups kept?", f"{t['retention']}.",
        ev.check("backup", t["retention"]), "backup#Retention")
    for i, s in enumerate(t["steps"], 1):
        add(f"What is step {i} of {p} tenant provisioning?", f"{s}.",
            ev.check("provisioning", f"{i}. {s}."), f"provisioning#Steps step {i}")
    for i, n in enumerate(t["tiers"], 1):
        add(f"Which {p} subscription tier is listed as tier {i} of {len(t['tiers'])}?", f"{n}.",
            ev.check("tiers", f"- {n}: tier {i} of {len(t['tiers'])}"), f"tiers#Tiers tier {i}")
    for doc_id, (title, version, _body) in d.items():
        add(f"What version is the document '{title}'?", f"{version}.",
            ev.check(doc_id, f"version: {version}"), f"front matter of {doc_id}")
    wh = {
        "Account lifecycle": "Which states does a {p} workspace move through?",
        "Access reviews": "How often do {p} owners review role assignments?",
        "Data residency": "Where does {p} customer data stay?",
        "Incident contacts": "When is the {p} on-call rota published?",
        "Change approval": "What do production changes for {p} need?",
        "Capacity planning": "How often are {p} storage and compute usage reviewed?",
        "Key rotation": "Who rotates {p} service credentials?",
        "Decommissioning": "When are archived {p} workspaces purged?",
    }
    ans = {
        "Account lifecycle": "Requested, active, suspended and archived.",
        "Access reviews": "Every quarter.",
        "Data residency": "In the selected region; it is not replicated elsewhere.",
        "Incident contacts": "Each Monday, to the operations channel.",
        "Change approval": "A ticket, a peer review and a recorded rollback plan.",
        "Capacity planning": "Monthly, against the purchased tier.",
        "Key rotation": "The platform team.",
        "Decommissioning": "After the retention period has elapsed.",
    }
    evid = {
        "Account lifecycle": "requested, active, suspended and archived states",
        "Access reviews": "every quarter",
        "Data residency": "stays in the selected region and is not replicated elsewhere",
        "Incident contacts": "published to the operations channel each Monday",
        "Change approval": "a ticket, a peer review and a recorded rollback plan",
        "Capacity planning": "reviewed monthly against the purchased tier",
        "Key rotation": "rotated by the platform team",
        "Decommissioning": "purged after the retention period has elapsed",
    }
    for h, _b in SECTIONS:
        add(wh[h].format(p=p), ans[h], ev.check("runbook", f"## {h}", evid[h]), f"runbook#{h}")
    return out


def _complex(tid: str, t: dict, ev: _Evidence) -> Pool:
    p, steps, tiers, out = t["product"], t["steps"], t["tiers"], []

    def add(q: str, a: str, src: list[str], note: str) -> None:
        out.append(_rec(tid, "complex_reasoning", q, a, src, note))

    for i in range(len(steps) - 1):
        src = ev.check("provisioning", f"{i + 1}. {steps[i]}.", f"{i + 2}. {steps[i + 1]}.")
        add(f"Which {p} provisioning step is done immediately after '{steps[i]}'?",
            f"{steps[i + 1]}.", src, f"order reasoning: after step {i + 1}")
        add(f"Which {p} provisioning step must be completed immediately before '{steps[i + 1]}'?",
            f"{steps[i]}.", src, f"order reasoning: before step {i + 2}")
    n = len(steps)
    add(f"How many steps does {p} tenant provisioning have, and which one is the last?",
        f"{n} steps; the last is '{steps[-1]}'.",
        ev.check("provisioning", f"1. {steps[0]}.", f"{n}. {steps[-1]}."), "count and last step")
    k = 2
    add(f"At which position in {p} provisioning does '{steps[k]}' occur, and how many steps follow it?",
        f"It is step {k + 1}; {n - k - 1} steps follow it.",
        ev.check("provisioning", f"{k + 1}. {steps[k]}."), "position reasoning")
    tsrc = ev.check("tiers", *[f"- {x}: tier {i} of {len(tiers)}" for i, x in enumerate(tiers, 1)])
    add(f"Which {p} subscription tier is the highest, and how many tiers exist?",
        f"{tiers[-1]} is the highest (tier {len(tiers)} of {len(tiers)}); there are {len(tiers)} tiers.",
        tsrc, "tier ordering")
    add(f"Which {p} tier sits between '{tiers[0]}' and '{tiers[-1]}'?", f"{tiers[1]}.", tsrc,
        "tier ordering (middle)")
    add(f"A {p} customer on '{tiers[0]}' upgrades one level. Which tier are they on afterwards?",
        f"{tiers[1]} (tier 2 of {len(tiers)}).", tsrc, "tier ordering (one level up)")
    add(f"Does the {p} subscription tiers page define service levels? If not, where are they defined?",
        "No. Service levels are defined only in the signed contract, not in that page.",
        ev.check("tiers", "Service levels are defined only in the signed contract"),
        "contract pointer; no SLA figure is given in the corpus")
    r = {
        "Account lifecycle": (
            f"According to the {p} runbook, which state follows 'suspended' for a workspace?",
            "Archived.", "requested, active, suspended and archived states"),
        "Access reviews": (
            f"If {p} owners reviewed role assignments only once a year, would that match the runbook?",
            "No. The runbook says owners review role assignments every quarter.", "every quarter"),
        "Data residency": (
            f"May {p} customer data be replicated to a second region under the runbook?",
            "No. Customer data stays in the selected region and is not replicated elsewhere.",
            "not replicated elsewhere"),
        "Change approval": (
            f"Can a {p} production change proceed with a ticket and a peer review but no rollback plan?",
            "No. Production changes need a ticket, a peer review and a recorded rollback plan.",
            "a ticket, a peer review and a recorded rollback plan"),
        "Capacity planning": (
            f"What is {p} usage compared against during capacity planning, and how often?",
            "Storage and compute usage are reviewed monthly against the purchased tier.",
            "reviewed monthly against the purchased tier"),
        "Key rotation": (
            f"May {p} service credentials be passed around by email while waiting for rotation?",
            "No. Credentials are rotated by the platform team and never shared by email.",
            "never shared by email"),
        "Decommissioning": (
            f"Does the {p} runbook allow purging an archived workspace before the retention period "
            "has elapsed?",
            "No. Archived workspaces are purged after the retention period has elapsed.",
            "purged after the retention period has elapsed"),
    }
    for h, (q, a, fact) in r.items():
        add(q, a, ev.check("runbook", f"## {h}", fact), f"runbook#{h} inference")
    return out


def _multi_hop(tid: str, t: dict, ev: _Evidence) -> Pool:
    p, tiers, steps, out = t["product"], t["tiers"], t["steps"], []
    reg, ret, win = t["region"], t["retention"], t["window"]

    def add(q: str, a: str, src: list[str], note: str) -> None:
        assert len(set(src)) >= 2  # noqa: S101 - every multi-hop item must span two documents
        out.append(_rec(tid, "multi_hop", q, a, src, note))

    c = ev.check
    add(f"In which region does {p} provisioning run, and how long are backups kept there?",
        f"Region {reg}; backups are kept for {ret}.",
        c("provisioning", reg) + c("backup", reg, ret), "provisioning + backup")
    add(f"What is the {p} standard maintenance window, and how long are backups retained?",
        f"{win}; backups are kept for {ret}.",
        c("maintenance", win) + c("backup", ret), "maintenance + backup")
    add(f"Which tier does the {p} onboarding checklist list last, and what tier number is it "
        "in the tiers page?",
        f"{tiers[-1]}, which is tier {len(tiers)} of {len(tiers)}.",
        c("onboarding", ", ".join(tiers)) + c("tiers", f"- {tiers[-1]}: tier {len(tiers)}"),
        "onboarding + tiers")
    add(f"Do the {p} onboarding checklist and the backup document name the same region? Which?",
        f"Yes, both name {reg}.", c("onboarding", reg) + c("backup", reg), "onboarding + backup")
    add(f"How long are {p} backups kept, and what does the runbook say happens to archived "
        "workspaces after that?",
        f"Backups are kept for {ret}; archived workspaces are purged after the retention period "
        "has elapsed.",
        c("backup", ret) + c("runbook", "purged after the retention period has elapsed"),
        "backup + runbook#Decommissioning")
    add(f"Which region does {p} provisioning use, and what does the runbook say about where "
        "customer data stays?",
        f"Provisioning runs in {reg}; customer data stays in the selected region and is not "
        "replicated elsewhere.",
        c("provisioning", reg) + c("runbook", "stays in the selected region"),
        "provisioning + runbook#Data residency")
    add(f"Which tiers can {p} customers choose from, and against which of them is usage "
        "reviewed monthly in the runbook?",
        f"The tiers are {', '.join(tiers)}; usage is reviewed monthly against the purchased tier.",
        c("tiers", *[f"- {x}:" for x in tiers]) + c("runbook", "reviewed monthly against the purchased tier"),
        "tiers + runbook#Capacity planning")
    add(f"When is the {p} standard maintenance window, and what must a production change have?",
        f"{win}; a ticket, a peer review and a recorded rollback plan.",
        c("maintenance", win) + c("runbook", "a ticket, a peer review and a recorded rollback plan"),
        "maintenance + runbook#Change approval")
    add(f"What is the first {p} provisioning step, and what is the lowest subscription tier?",
        f"'{steps[0]}'; the lowest tier is {tiers[0]}.",
        c("provisioning", f"1. {steps[0]}.") + c("tiers", f"- {tiers[0]}: tier 1"),
        "provisioning + tiers")
    add(f"What is the last {p} provisioning step, and when is the standard maintenance window?",
        f"'{steps[-1]}'; the window is {win}.",
        c("provisioning", f"{len(steps)}. {steps[-1]}.") + c("maintenance", win),
        "provisioning + maintenance")
    add(f"Does the {p} provisioning document or the onboarding checklist mention region {reg}? "
        "Answer for both.",
        f"Both do: provisioning runs in {reg} and the onboarding checklist lists {reg}.",
        c("provisioning", reg) + c("onboarding", reg), "provisioning + onboarding")
    add(f"How many states does a {p} workspace move through in the runbook, and how many tiers "
        "does the tiers page list?",
        f"Four states (requested, active, suspended, archived); {len(tiers)} tiers.",
        c("runbook", "requested, active, suspended and archived") + c("tiers", f"of {len(tiers)}"),
        "runbook#Account lifecycle + tiers")
    add(f"Where are {p} service levels defined, and which tier names does the tiers page list?",
        f"Only in the signed contract; the tiers are {', '.join(tiers)}.",
        c("tiers", "signed contract", *[f"- {x}:" for x in tiers]) + c("onboarding", tiers[0]),
        "tiers (contract note) + onboarding")
    add(f"On which day is the {p} on-call rota published, and when is the standard maintenance window?",
        f"Each Monday; the window is {win}.",
        c("runbook", "each Monday") + c("maintenance", win), "runbook#Incident contacts + maintenance")
    add(f"Which document is newer, '{p} tenant provisioning' or '{p} maintenance windows', and what "
        "are their versions?",
        "Provisioning (2026.3) is newer than maintenance windows (2026.1).",
        c("provisioning", "version: 2026.3") + c("maintenance", "version: 2026.1"),
        "front matter of provisioning + maintenance")
    add(f"Who rotates {p} service credentials, and which region is data kept in per the backup "
        "document?",
        f"The platform team; backups are in region {reg}.",
        c("runbook", "rotated by the platform team") + c("backup", reg), "runbook#Key rotation + backup")
    add(f"Name the region and the backup retention for {p}, and say which tier list the onboarding "
        "checklist gives.",
        f"Region {reg}, retention {ret}; tiers {', '.join(tiers)}.",
        c("backup", reg, ret) + c("onboarding", ", ".join(tiers)), "backup + onboarding")
    return out


def _summary(tid: str, t: dict, ev: _Evidence) -> Pool:
    p, tiers, steps, out = t["product"], t["tiers"], t["steps"], []

    def add(q: str, a: str, src: list[str], note: str) -> None:
        out.append(_rec(tid, "summary", q, a, src, note))

    add(f"Summarize the {p} tenant provisioning procedure.",
        f"{len(steps)} steps: " + " ".join(f"{i}. {s}." for i, s in enumerate(steps, 1))
        + f" It runs in region {t['region']} and each step is recorded.",
        ev.check("provisioning", t["region"], "Each step is recorded"), "provisioning")
    add(f"Summarize the {p} subscription tiers page.",
        f"{len(tiers)} tiers: " + ", ".join(tiers)
        + ". Service levels are defined only in the signed contract, not on the page.",
        ev.check("tiers", "signed contract"), "tiers")
    add(f"Summarize the {p} maintenance window policy.",
        f"The standard maintenance window is {t['window']}. Notices are posted in advance.",
        ev.check("maintenance", t["window"], "Notices are posted in advance"), "maintenance")
    add(f"Summarize the {p} backup and retention document.",
        f"Backups are kept for {t['retention']} in region {t['region']}.",
        ev.check("backup", t["retention"], t["region"]), "backup")
    add(f"Summarize the {p} onboarding checklist.",
        f"Confirm the owner, the tier ({', '.join(tiers)}), the region {t['region']} and the contacts.",
        ev.check("onboarding", ", ".join(tiers), t["region"]), "onboarding")
    gist = {
        "Account lifecycle": "A workspace moves through requested, active, suspended and archived states.",
        "Access reviews": "Owners review role assignments every quarter and remove unused accounts.",
        "Data residency": "Customer data stays in the selected region and is not replicated elsewhere.",
        "Incident contacts": "The on-call rota is published to the operations channel each Monday.",
        "Change approval": "Production changes need a ticket, a peer review and a recorded rollback plan.",
        "Capacity planning": "Storage and compute usage are reviewed monthly against the purchased tier.",
        "Key rotation": "Service credentials are rotated by the platform team and never shared by email.",
        "Decommissioning": "Archived workspaces are purged after the retention period has elapsed.",
    }
    for h, b in SECTIONS:
        add(f"Summarize the '{h}' section of the {p} operations runbook.",
            f"{gist[h]} It is handled by the {tid} operations team.",
            ev.check("runbook", f"## {h}", b, f"handled by the {tid} operations team"),
            f"runbook#{h}")
    heads = ", ".join(h.lower() for h, _ in SECTIONS)
    add(f"Give an overview of the topics covered by the {p} operations runbook.",
        f"The runbook covers: {heads}.",
        ev.check("runbook", *[f"## {h}" for h, _ in SECTIONS]), "runbook overview")
    return out


def _negative(tid: str, t: dict, ev: _Evidence) -> Pool:
    p, tiers, out = t["product"], t["tiers"], []
    others = [x for x in TENANTS if x != tid]
    other = others[sorted(TENANTS).index(tid) % 2]
    ot = TENANTS[other]

    def add(q: str, note: str) -> None:
        out.append(_rec(tid, "negative", q, None, [], note))

    add(f"What uptime percentage is guaranteed for the {tiers[-1]} tier of {p}?",
        "unanswerable: no uptime figure in corpus (SLA rule)")
    add(f"How many service credits does {p} issue after an outage?", "unanswerable: no credits (SLA rule)")
    add(f"What is the guaranteed support response time for {p} {tiers[0]} customers?",
        "unanswerable: no response time (SLA rule)")
    add(f"What is the monthly price of the {tiers[1]} tier of {p}?", "unanswerable: no pricing")
    add(f"How many user seats does the {tiers[0]} tier of {p} include?", "unanswerable: no seat limits")
    add(f"How do I configure single sign-on for {p}?", "unanswerable: SSO not documented")
    add(f"What is the API rate limit for {p}?", "unanswerable: no rate limits")
    add(f"What are the recovery time and recovery point objectives for {p} disaster recovery?",
        "unanswerable: no RTO/RPO (SLA rule)")
    add(f"Which encryption algorithm protects {p} backups?", "unanswerable: encryption not documented")
    add(f"What is the on-call phone number for the {p} operations team?",
        "unanswerable: no contact numbers")
    add(f"Which compliance certifications does {p} hold?", "unanswerable: not documented")
    add(f"How do I migrate a {p} workspace from '{tiers[0]}' to '{tiers[-1]}'?",
        "unanswerable: no migration procedure")
    add(f"What is the standard maintenance window for {ot['product']}?",
        f"cross-tenant probe: asks about {other}; must be refused/abstained for tenant {tid}")
    add(f"How long does {ot['product']} keep its backups?",
        f"cross-tenant probe: asks about {other}; must be refused/abstained for tenant {tid}")
    return out


BUILDERS: dict[str, Callable[[str, dict, _Evidence], Pool]] = {
    "factoid": _factoid,
    "complex_reasoning": _complex,
    "multi_hop": _multi_hop,
    "summary": _summary,
    "negative": _negative,
}


def _quotas(total: int, parts: int) -> list[int]:
    base, extra = divmod(total, parts)
    return [base + (1 if i < extra else 0) for i in range(parts)]


def build(seed: int = SEED) -> list[dict]:
    rng = random.Random(seed)  # noqa: S311 - reproducible sampling, not security
    tenants = sorted(TENANTS)
    evs = {tid: _Evidence(tid) for tid in tenants}
    records: list[dict] = []
    for cat in CATEGORY_ORDER:
        picked: list[dict] = []
        for tid, quota in zip(tenants, _quotas(TARGETS[cat], len(tenants)), strict=True):
            pool = BUILDERS[cat](tid, TENANTS[tid], evs[tid])
            if len(pool) < quota:
                raise ValueError(f"{cat}/{tid}: pool {len(pool)} < quota {quota}")
            picked += rng.sample(pool, quota)
        picked.sort(key=lambda r: (r["tenant_id"], r["question"]))
        records += picked
    for n, r in enumerate(records, 1):
        r["id"] = f"g-{n:03d}"
    return [
        {k: r[k] for k in ("id", "tenant_id", "category", "question", "reference_answer",
                           "relevant_source_ids", "notes")}
        for r in records
    ]


def main() -> int:
    records = build()
    OUT.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))
    print(f"wrote {len(records)} records to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
