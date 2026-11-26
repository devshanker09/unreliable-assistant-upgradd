"""Per-tenant index shards (design.md §5.4, ADR-012).

Layout ``indexes/{tenant_id}/``: ``chunks.jsonl``, ``bm25.json``, ``hnsw.faiss``, ``shard.json``
(the shard manifest). No pickle anywhere. A shard is loaded only after:

1. the tenant is found in the registry *under that tenant's row-level-security binding* (an
   unknown or disabled tenant is ``E_RBAC``, never an empty search);
2. the directory path built from the registry entry is a real directory directly under the index
   root (no traversal, no symlink);
3. ``sha256(shard.json)`` equals the registry digest and every file digest in it matches;
4. the embedder revision equals the pinned model revision, and every chunk record names this tenant.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlalchemy import Engine, text

from contracts.errors import ErrorCode
from retrieval.bm25 import Bm25Index
from retrieval.index import VectorIndex, make_index
from state.db import check_tenant, tenant_tx
from state.errors import StateError, TenantScopeError

SHARD_FILES = ("chunks.jsonl", "bm25.json", "hnsw.faiss")
MANIFEST = "shard.json"


class ShardIntegrityError(StateError):
    def __init__(self, reason: str) -> None:
        super().__init__(ErrorCode.E_INTERNAL, reason)


@dataclass(frozen=True)
class ChunkRecord:
    chunk_id: str  # SHA-256 chunk_hash
    tenant_id: str
    doc_id: str
    title: str
    section: str
    version: str
    date: str
    text: str


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def write_shard(
    dest: Path,
    tenant_id: str,
    chunks: list[ChunkRecord],
    bm25: Bm25Index,
    index: VectorIndex,
    embedder_name: str,
    embedder_revision: str,
    dim: int,
) -> str:
    """Write a complete shard into ``dest`` (an empty directory); return the manifest digest."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "chunks.jsonl").write_text(
        "".join(json.dumps(asdict(c), sort_keys=True, ensure_ascii=False) + "\n" for c in chunks)
    )
    (dest / "bm25.json").write_text(json.dumps(bm25.to_json(), sort_keys=True))
    index.save(dest / "hnsw.faiss")
    manifest = {
        "format": 1,
        "tenant_id": tenant_id,
        "chunk_count": len(chunks),
        "embedder": {"name": embedder_name, "revision": embedder_revision, "dim": dim},
        "files": {f: sha256_bytes((dest / f).read_bytes()) for f in SHARD_FILES},
    }
    body = json.dumps(manifest, sort_keys=True, indent=2).encode()
    (dest / MANIFEST).write_bytes(body)
    return sha256_bytes(body)


@dataclass(frozen=True)
class ShardRef:
    tenant_id: str
    path: Path
    manifest_sha256: str
    chunk_count: int
    embedder_name: str
    embedder_revision: str


class ShardResolver:
    """Registry lookup under row-level security: a tenant can only ever find its own row."""

    def __init__(self, engine: Engine, indexes_dir: Path) -> None:
        self.engine = engine
        self.root = indexes_dir

    def resolve(self, tenant_id: str) -> ShardRef:
        check_tenant(tenant_id)
        with tenant_tx(self.engine, tenant_id) as c:
            row = c.execute(
                text(
                    "SELECT shard_dir, status, manifest_sha256, chunk_count, embedder_name, "
                    "embedder_revision FROM shard_registry WHERE tenant_id = :t"
                ),
                {"t": tenant_id},
            ).one_or_none()
        if row is None or row.status != "active":
            raise TenantScopeError("unknown_tenant")  # not an empty result
        if row.shard_dir != tenant_id:  # the DB also checks this; defence in depth
            raise TenantScopeError("bad_shard_entry")
        path = self.root / row.shard_dir
        try:
            real_root = self.root.resolve(strict=True)
            if (
                path.is_symlink()
                or not path.is_dir()
                or path.resolve(strict=True).parent != real_root
            ):
                raise TenantScopeError("bad_shard_path")
        except OSError:
            raise TenantScopeError("bad_shard_path") from None
        return ShardRef(
            tenant_id,
            path,
            row.manifest_sha256,
            row.chunk_count,
            row.embedder_name,
            row.embedder_revision,
        )


@dataclass
class Shard:
    tenant_id: str
    chunks: list[ChunkRecord]
    by_id: dict[str, int]
    bm25: Bm25Index
    index: VectorIndex
    manifest_sha256: str


def load_shard(ref: ShardRef, expected_embedder_revision: str, index_type: str = "hnsw") -> Shard:
    mpath = ref.path / MANIFEST
    body = mpath.read_bytes() if mpath.is_file() else b""
    if sha256_bytes(body) != ref.manifest_sha256:
        raise ShardIntegrityError("manifest_digest_mismatch")
    m = json.loads(body)
    if m.get("tenant_id") != ref.tenant_id:
        raise ShardIntegrityError("shard_tenant_mismatch")
    if (
        m["embedder"]["revision"] != expected_embedder_revision
        or ref.embedder_revision != expected_embedder_revision
    ):
        raise ShardIntegrityError("embedder_revision_mismatch")
    for f in SHARD_FILES:
        p = ref.path / f
        if not p.is_file() or sha256_bytes(p.read_bytes()) != m["files"].get(f):
            raise ShardIntegrityError("file_digest_mismatch")
    chunks = [
        ChunkRecord(**json.loads(line))
        for line in (ref.path / "chunks.jsonl").read_text().splitlines()
    ]
    if len(chunks) != m["chunk_count"] or any(c.tenant_id != ref.tenant_id for c in chunks):
        raise ShardIntegrityError("chunk_records_invalid")
    bm25 = Bm25Index.from_json(json.loads((ref.path / "bm25.json").read_text()))
    index = make_index(index_type)
    index.load(ref.path / "hnsw.faiss")
    if index.size != len(chunks) or len(bm25.doc_len) != len(chunks):
        raise ShardIntegrityError("index_size_mismatch")
    return Shard(
        ref.tenant_id,
        chunks,
        {c.chunk_id: i for i, c in enumerate(chunks)},
        bm25,
        index,
        ref.manifest_sha256,
    )


class ShardStore:
    """Lazy-loading LRU cache of verified shards, keyed by tenant and manifest digest."""

    def __init__(
        self,
        resolver: ShardResolver,
        embedder_revision: str,
        cap: int = 8,
        index_type: str = "hnsw",
    ) -> None:
        self.resolver, self.rev, self.cap, self.index_type = (
            resolver,
            embedder_revision,
            cap,
            index_type,
        )
        self._cache: OrderedDict[tuple[str, str], Shard] = OrderedDict()
        self._lock = threading.Lock()
        self.loads = 0

    def get(self, tenant_id: str) -> Shard:
        ref = self.resolver.resolve(tenant_id)  # always consults the registry, even on a cache hit
        key = (tenant_id, ref.manifest_sha256)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        shard = load_shard(ref, self.rev, self.index_type)
        with self._lock:
            for k in [k for k in self._cache if k[0] == tenant_id]:
                del self._cache[k]  # drop stale versions of this tenant
            self._cache[key] = shard
            self.loads += 1
            while len(self._cache) > self.cap:
                self._cache.popitem(last=False)
        return shard
