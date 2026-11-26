"""Tenant ingest (design.md §5.4): documents -> chunks -> BM25 + HNSW shard -> registry.

Run by an operator with the schema-owner URL (DATABASE_ADMIN_URL); the retrieval server's
least-privilege role can only read the registry. Each document is scanned before indexing with
the M2 guardrails: detected PII or prompt-injection patterns QUARANTINE the document (it is not
indexed; only its id and rule labels are reported, never its text). Retrieved text is data, never
instructions; the quarantine reduces what an indirect injection can reach (design §18).
"""

from __future__ import annotations

import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import Engine, text
from tokenizers import Tokenizer

from plugins.injection_shield import InjectionShield
from retrieval.bm25 import K1, B, Bm25Index
from retrieval.chunking import chunk_text
from retrieval.index import make_index
from retrieval.shards import ChunkRecord, write_shard
from retrieval.text import chunk_hash, lexical_tokens
from state.db import check_tenant
from state.guards import find_pii, has_secret

_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_HEADING = re.compile(r"^#{1,3}\s+(.+)$", re.M)
_SHIELD = InjectionShield()


@dataclass
class IngestReport:
    tenant_id: str
    chunks: int = 0
    documents: int = 0
    duplicates_dropped: int = 0
    quarantined: list[tuple[str, list[str]]] = field(default_factory=list)  # (doc_id, labels)
    manifest_sha256: str = ""


def parse_document(path: Path) -> tuple[dict[str, str], str]:
    raw = path.read_text(encoding="utf-8")
    m = _FRONT.match(raw)
    meta = {}
    if m:
        for line in m.group(1).splitlines():
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
        raw = raw[m.end() :]
    return meta, raw


def _section_at(headings: list[tuple[int, str]], pos: int) -> str:
    cur = ""
    for start, title in headings:
        if start <= pos:
            cur = title
    return cur


def scan_document(tenant_id: str, body: str) -> list[str]:
    labels: list[str] = []
    labels += [f"pii:{k.lower()}" for k in find_pii(body)]
    if has_secret(body):
        labels.append("secret")
    scan = _SHIELD.scan(body, tenant_id)
    if scan.blocked:
        labels += [f"injection:{r}" for r in scan.rule_ids]
    return labels


def ingest_tenant(
    tenant_id: str,
    corpus_dir: Path,
    embedder,
    tokenizer: Tokenizer,
    indexes_dir: Path,
    admin_engine: Engine | None,
    index_type: str = "hnsw",
) -> IngestReport:
    check_tenant(tenant_id)
    rep = IngestReport(tenant_id)
    records: list[ChunkRecord] = []
    seen: set[str] = set()
    for path in sorted(corpus_dir.glob("*.md")):
        meta, body = parse_document(path)
        doc_id = meta.get("doc_id") or f"{tenant_id}.{path.stem}"
        labels = scan_document(tenant_id, body)
        if labels:
            rep.quarantined.append((doc_id, labels))
            continue
        rep.documents += 1
        headings = [(m.start(), m.group(1).strip()) for m in _HEADING.finditer(body)]
        for rc in chunk_text(body, tokenizer):
            h = chunk_hash(rc.text)
            if h in seen:
                rep.duplicates_dropped += 1
                continue
            seen.add(h)
            records.append(
                ChunkRecord(
                    h,
                    tenant_id,
                    doc_id,
                    meta.get("title", doc_id),
                    _section_at(headings, rc.start_char),
                    meta.get("version", ""),
                    meta.get("date", ""),
                    rc.text,
                )
            )
    rep.chunks = len(records)
    if not records:
        raise ValueError("no indexable documents")
    vectors = embedder.embed_passages([r.text for r in records])
    bm25 = Bm25Index.build([lexical_tokens(r.text) for r in records], K1, B)
    index = make_index(index_type)
    index.build(vectors)

    indexes_dir.mkdir(parents=True, exist_ok=True)
    tmp = indexes_dir / f".tmp-{tenant_id}-{uuid.uuid4().hex[:8]}"
    try:
        rep.manifest_sha256 = write_shard(
            tmp,
            tenant_id,
            records,
            bm25,
            index,
            embedder.name,
            embedder.revision,
            int(vectors.shape[1]),
        )
        final = indexes_dir / tenant_id
        old = indexes_dir / f".old-{tenant_id}-{uuid.uuid4().hex[:8]}"
        if final.exists():
            final.rename(old)
        tmp.rename(final)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if admin_engine is not None:
        with admin_engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO shard_registry (tenant_id, shard_dir, status, manifest_sha256, "
                    "chunk_count, embedder_name, embedder_revision) "
                    "VALUES (:t, :t, 'active', :m, :n, :en, :er) "
                    "ON CONFLICT (tenant_id) DO UPDATE SET status='active', manifest_sha256=:m, "
                    "chunk_count=:n, embedder_name=:en, embedder_revision=:er, built_at=now()"
                ),
                {
                    "t": tenant_id,
                    "m": rep.manifest_sha256,
                    "n": rep.chunks,
                    "en": embedder.name,
                    "er": embedder.revision,
                },
            )
    return rep
