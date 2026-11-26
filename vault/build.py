"""Generate the synthetic vault from the synthetic corpus, and ``graph.json`` per tenant.

``python -m vault.build``: one atomic note per corpus section; each note links to the previous and
next section of its document and to the document hub note; hubs link to the other topic hubs of the
same tenant. Every note id is prefixed with the tenant id so ids never collide across tenants.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from vault.graph import write_graph_json

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "corpus"
VAULT = ROOT / "knowledge_vault"
_RISK = {"provisioning": "high", "maintenance": "medium", "tiers": "low"}


def _frontmatter_and_sections(text: str) -> tuple[dict, list[tuple[str, str]]]:
    _, fm, body = text.split("---\n", 2)
    meta = yaml.safe_load(fm)
    parts = re.split(r"^## (.+)$", body, flags=re.MULTILINE)
    sections = [(parts[i].strip(), parts[i + 1].strip()) for i in range(1, len(parts) - 1, 2)]
    return meta, sections


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def build_tenant(tenant_dir: Path, out_root: Path) -> int:
    tenant = tenant_dir.name
    out = out_root / tenant
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.md"):
        old.unlink()
    docs = [(p.stem, *_frontmatter_and_sections(p.read_text(encoding="utf-8")))
            for p in sorted(tenant_dir.glob("*.md"))]  # fmt: skip
    hubs = [f"{tenant}.{topic}" for topic, _, _ in docs]
    count = 0
    for topic, meta, sections in docs:
        hub_id = f"{tenant}.{topic}"
        ids = [f"{hub_id}.{_slug(h)}" for h, _ in sections]
        other_hubs = " ".join(f"[[{h}]]" for h in hubs if h != hub_id)
        hub_body = (
            f"{meta['title']}. Sections: "
            + " ".join(f"[[{i}]]" for i in ids)
            + f"\n\nSee also: {other_hubs}"
        )
        notes = [(hub_id, meta["title"], hub_body)]
        for n, (i, (heading, body)) in enumerate(zip(ids, sections, strict=True)):
            nbrs = (
                [hub_id] + ([ids[n - 1]] if n else []) + ([ids[n + 1]] if n + 1 < len(ids) else [])
            )
            notes.append(
                (
                    i,
                    f"{meta['title']}: {heading}",
                    body + "\n\nRelated: " + " ".join(f"[[{x}]]" for x in nbrs),
                )
            )
        for note_id, title, body in notes:
            fm = {
                "id": note_id,
                "title": title,
                "domain": topic,
                "risk_tier": _RISK.get(topic, "low"),
                "version": str(meta["version"]),
            }
            (out / f"{note_id}.md").write_text(
                "---\n" + yaml.safe_dump(fm, sort_keys=True) + "---\n" + body + "\n",
                encoding="utf-8",
            )
            count += 1
    write_graph_json(out_root, tenant)
    return count


def main() -> None:
    for tenant_dir in sorted(p for p in CORPUS.iterdir() if p.is_dir()):
        print(tenant_dir.name, build_tenant(tenant_dir, VAULT), "notes")  # noqa: T201


if __name__ == "__main__":
    main()
