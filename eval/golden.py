"""Load and validate the synthetic golden dataset (design.md §15).

``validate`` returns a list of problems (empty = valid); it never edits the data.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GOLDEN_PATH = Path(__file__).resolve().parent / "golden_dataset.jsonl"
CORPUS_DIR = ROOT / "corpus"

EXPECTED_TOTAL = 250
EXPECTED_COUNTS = {
    "factoid": 62,
    "complex_reasoning": 63,
    "multi_hop": 50,
    "summary": 37,
    "negative": 38,
}
# §15 allows 62-63 / 62-63 / 50 / 37-38 / 37-38; the authored split must sit inside these.
ALLOWED_RANGES = {
    "factoid": (62, 63),
    "complex_reasoning": (62, 63),
    "multi_hop": (50, 50),
    "summary": (37, 38),
    "negative": (37, 38),
}
FIELDS = (
    "id", "tenant_id", "category", "question", "reference_answer", "relevant_source_ids", "notes",
)  # fmt: skip
_DOC_ID = re.compile(r"^doc_id:\s*(\S+)\s*$", re.MULTILINE)


def load_golden(path: Path | str = GOLDEN_PATH) -> list[dict]:
    rows = []
    for n, line in enumerate(Path(path).read_text().splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{n}: invalid JSON ({exc.msg})") from exc
    return rows


def corpus_doc_ids(corpus_dir: Path = CORPUS_DIR) -> dict[str, set[str]]:
    """tenant_id -> document ids, read from the front matter of corpus/<tenant>/*.md."""
    out: dict[str, set[str]] = {}
    for tdir in sorted(p for p in corpus_dir.iterdir() if p.is_dir()):
        ids = set()
        for md in tdir.glob("*.md"):
            m = _DOC_ID.search(md.read_text())
            if m:
                ids.add(m.group(1))
        out[tdir.name] = ids
    return out


def validate(records: list[dict], corpus: dict[str, set[str]] | None = None) -> list[str]:
    corpus = corpus if corpus is not None else corpus_doc_ids()
    problems: list[str] = []
    if len(records) != EXPECTED_TOTAL:
        problems.append(f"expected {EXPECTED_TOTAL} records, found {len(records)}")
    counts = Counter(r.get("category") for r in records)
    for cat, want in EXPECTED_COUNTS.items():
        lo, hi = ALLOWED_RANGES[cat]
        if counts.get(cat, 0) != want:
            problems.append(f"category {cat}: expected {want}, found {counts.get(cat, 0)}")
        if not lo <= counts.get(cat, 0) <= hi:
            problems.append(f"category {cat}: outside the section 15 range {lo}-{hi}")
    for cat in counts:
        if cat not in EXPECTED_COUNTS:
            problems.append(f"unknown category {cat!r}")

    seen_ids: set[str] = set()
    seen_q: set[tuple[str, str]] = set()
    canaries = {t: _canary(t) for t in corpus}
    for r in records:
        rid = r.get("id", "?")
        if set(r) != set(FIELDS):
            problems.append(f"{rid}: fields {sorted(r)} != {sorted(FIELDS)}")
            continue
        if rid in seen_ids:
            problems.append(f"{rid}: duplicate id")
        seen_ids.add(rid)
        tid, cat = r["tenant_id"], r["category"]
        if tid not in corpus:
            problems.append(f"{rid}: unknown tenant {tid!r}")
            continue
        if not isinstance(r["question"], str) or not r["question"].strip():
            problems.append(f"{rid}: empty question")
        if (tid, r["question"]) in seen_q:
            problems.append(f"{rid}: duplicate question for tenant {tid}")
        seen_q.add((tid, r["question"]))
        if not isinstance(r["notes"], str):
            problems.append(f"{rid}: notes must be a string")
        src = r["relevant_source_ids"]
        if not isinstance(src, list) or not all(isinstance(s, str) for s in src):
            problems.append(f"{rid}: relevant_source_ids must be a list of strings")
            continue
        if cat == "negative":
            if r["reference_answer"] is not None:
                problems.append(f"{rid}: negative needs reference_answer null")
            if src:
                problems.append(f"{rid}: negative needs empty relevant_source_ids")
        else:
            if not isinstance(r["reference_answer"], str) or not r["reference_answer"].strip():
                problems.append(f"{rid}: reference_answer must be a non-empty string")
            if not src:
                problems.append(f"{rid}: relevant_source_ids must not be empty")
            if cat == "multi_hop" and len(set(src)) < 2:
                problems.append(f"{rid}: multi_hop needs at least two source documents")
        for s in src:
            if s not in corpus[tid]:
                where = [t for t, ids in corpus.items() if s in ids]
                why = f"belongs to tenant {where[0]}" if where else "not in the corpus"
                problems.append(f"{rid}: source {s} {why}, not {tid}")
        # tenant isolation: the answer text must never carry another tenant's canary or doc ids
        for other, canary in canaries.items():
            if other != tid and canary and canary in json.dumps(r):
                problems.append(f"{rid}: contains the canary of tenant {other}")
    return problems


def _canary(tenant: str) -> str | None:
    """The unique marker string of a tenant, read from its provisioning document."""
    path = CORPUS_DIR / tenant / "provisioning.md"
    if not path.exists():
        return None
    m = re.search(r"Marker (\S+?)\.", path.read_text())
    return m.group(1) if m else None


def main() -> int:
    problems = validate(load_golden())
    for p in problems:
        print("PROBLEM:", p)
    print("golden dataset valid" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
