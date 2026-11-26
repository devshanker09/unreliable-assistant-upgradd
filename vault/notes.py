"""Atomic notes: YAML frontmatter (id, domain, risk_tier, version) + ``[[wikilinks]]``.

Notes live under ``knowledge_vault/<tenant_id>/``; a tenant's graph only ever contains that
tenant's notes, so a traversal cannot cross tenants (design §18).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

REQUIRED = ("id", "domain", "risk_tier", "version")
_WIKILINK = re.compile(r"\[\[([^\[\]|#]+?)(?:[|#][^\[\]]*)?\]\]")
_FRONT = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.DOTALL)
_ID = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


class NoteError(ValueError):
    pass


@dataclass(frozen=True)
class Note:
    id: str
    domain: str
    risk_tier: str
    version: str
    title: str
    body: str
    links: tuple[str, ...]


def parse_note(text: str, fallback_title: str = "") -> Note:
    m = _FRONT.match(text)
    if not m:
        raise NoteError("missing_frontmatter")
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        raise NoteError("bad_frontmatter") from None
    if not isinstance(meta, dict):
        raise NoteError("bad_frontmatter")
    missing = [k for k in REQUIRED if meta.get(k) in (None, "")]
    if missing:
        raise NoteError("missing_fields:" + ",".join(missing))
    note_id = str(meta["id"])
    if not _ID.fullmatch(note_id):
        raise NoteError("bad_id")
    body = m.group(2).strip()
    links = tuple(dict.fromkeys(w.strip() for w in _WIKILINK.findall(body)))
    return Note(
        id=note_id,
        domain=str(meta["domain"]),
        risk_tier=str(meta["risk_tier"]),
        version=str(meta["version"]),
        title=str(meta.get("title") or fallback_title or note_id),
        body=body,
        links=links,
    )


def load_notes(directory: Path) -> list[Note]:
    notes: list[Note] = []
    for path in sorted(directory.glob("*.md")):
        notes.append(parse_note(path.read_text(encoding="utf-8"), path.stem))
    ids = [n.id for n in notes]
    if len(ids) != len(set(ids)):
        raise NoteError("duplicate_ids")
    return notes
