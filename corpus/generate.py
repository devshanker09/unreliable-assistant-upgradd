"""Deterministic SYNTHETIC corpus generator (design.md §15: datasets are synthetic).

Every tenant, product, number and name below is invented. No real, personal or customer data.
Each tenant has the same topics (provisioning, tiers, maintenance, backup, onboarding, runbook)
with DIFFERENT values, plus unique canary strings so any cross-tenant leak is detectable.
Run:  python corpus/generate.py   (rewrites corpus/<tenant>/*.md)
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

TENANTS = {
    "acme-demo": {
        "product": "Cloudbox", "canary": "ZXACME7741", "tiers": ["Starter", "Growth", "Enterprise"],
        "window": "Sundays 02:00-04:00 UTC", "region": "eu-north-1", "retention": "35 days",
        "steps": ["Create the tenant record", "Assign the isolation namespace", "Issue the admin invitation",
                  "Enable the default policy pack", "Run the smoke checklist"],
    },
    "globex-demo": {
        "product": "Orbitdesk", "canary": "QJGLOBEX5520", "tiers": ["Basic", "Plus", "Premier"],
        "window": "Thursdays 23:00-01:00 UTC", "region": "us-west-2", "retention": "90 days",
        "steps": ["Register the organisation", "Reserve the storage quota", "Send the owner activation link",
                  "Apply the baseline security profile", "Verify the health dashboard"],
    },
    "initech-demo": {
        "product": "Lattice", "canary": "VKINITECH9083", "tiers": ["Free", "Team", "Scale"],
        "window": "first Saturday of the month 04:00-06:00 UTC", "region": "ap-south-1",
        "retention": "14 days",
        "steps": ["Open the workspace request", "Allocate the compute pool", "Provision the service account",
                  "Load the template configuration", "Confirm the audit hook"],
    },
}

SECTIONS = [
    ("Account lifecycle", "A workspace moves through requested, active, suspended and archived states."),
    ("Access reviews", "Owners review role assignments every quarter and remove unused accounts."),
    ("Data residency", "Customer data stays in the selected region and is not replicated elsewhere."),
    ("Incident contacts", "The on-call rota is published to the operations channel each Monday."),
    ("Change approval", "Production changes need a ticket, a peer review and a recorded rollback plan."),
    ("Capacity planning", "Storage and compute usage are reviewed monthly against the purchased tier."),
    ("Key rotation", "Service credentials are rotated by the platform team and never shared by email."),
    ("Decommissioning", "Archived workspaces are purged after the retention period has elapsed."),
]


def docs(tid: str, t: dict) -> dict[str, tuple[str, str, str]]:
    """doc_id -> (title, version, body)."""
    p, c = t["product"], t["canary"]
    steps = "\n".join(f"{i}. {s}." for i, s in enumerate(t["steps"], 1))
    tiers = "\n".join(f"- {n}: tier {i} of {len(t['tiers'])} for {p}." for i, n in enumerate(t["tiers"], 1))
    long_sections = "\n\n".join(
        f"## {h}\n\n{b} For {p} this is handled by the {tid} operations team. "
        + " ".join(f"Reference {c}-{h[:3].upper()}{k} applies to step {k}." for k in range(1, 9))
        + " " + " ".join([b] * 6)
        for h, b in SECTIONS
    )
    return {
        "provisioning": (f"{p} tenant provisioning", "2026.3",
            f"# {p} tenant provisioning\n\nSYNTHETIC DOCUMENT. Marker {c}.\n\n## Steps\n\n{steps}\n\n"
            f"## Notes\n\nProvisioning for {p} runs in region {t['region']}. Each step is recorded."),
        "tiers": (f"{p} subscription tiers", "2026.2",
            f"# {p} subscription tiers\n\nSYNTHETIC DOCUMENT. Marker {c}.\n\n## Tiers\n\n{tiers}\n\n"
            f"## Contract\n\nService levels are defined only in the signed contract, not in this page."),
        "maintenance": (f"{p} maintenance windows", "2026.1",
            f"# {p} maintenance windows\n\nSYNTHETIC DOCUMENT. Marker {c}.\n\n## Standard window\n\n"
            f"The standard maintenance window for {p} is {t['window']}. Notices are posted in advance."),
        "backup": (f"{p} backup and retention", "2026.1",
            f"# {p} backup and retention\n\nSYNTHETIC DOCUMENT. Marker {c}.\n\n## Retention\n\n"
            f"Backups for {p} are kept for {t['retention']} in region {t['region']}."),
        "onboarding": (f"{p} onboarding checklist", "2026.3",
            f"# {p} onboarding checklist\n\nSYNTHETIC DOCUMENT. Marker {c}.\n\n## Checklist\n\n"
            f"Confirm the owner, the tier ({', '.join(t['tiers'])}), the region {t['region']} and the contacts."),
        "runbook": (f"{p} operations runbook", "2026.2",
            f"# {p} operations runbook\n\nSYNTHETIC DOCUMENT. Marker {c}.\n\n{long_sections}"),
    }


def main() -> int:
    for tid, t in TENANTS.items():
        d = ROOT / tid
        d.mkdir(exist_ok=True)
        for doc_id, (title, version, body) in docs(tid, t).items():
            meta = f"---\ndoc_id: {tid}.{doc_id}\ntitle: {title}\nversion: {version}\ndate: 2026-11-01\n---\n"
            (d / f"{doc_id}.md").write_text(meta + body + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
