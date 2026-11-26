"""Chunking, hashing, BM25, HNSW and RRF (design.md §5). No model files needed."""

from __future__ import annotations

import math

import numpy as np
import pytest
from rank_bm25 import BM25Okapi
from tokenizers import Tokenizer, models, pre_tokenizers

from retrieval.bm25 import Bm25Index
from retrieval.chunking import chunk_text
from retrieval.index import HnswIndex, IvfPqIndex, make_index
from retrieval.rrf import fuse
from retrieval.text import chunk_hash, lexical_tokens, normalize


def word_tokenizer() -> Tokenizer:
    """Offsets-aware whitespace tokenizer: one token per word, enough to test window maths."""
    vocab = {"[UNK]": 0}
    tok = Tokenizer(models.WordLevel(vocab, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    return tok


# ---- text / hashing ---------------------------------------------------------------------------
def test_hash_ignores_case_and_whitespace_but_not_content():
    assert chunk_hash("Hello   World\n") == chunk_hash("hello world")
    assert chunk_hash("hello world") != chunk_hash("hello worlds")
    assert len(chunk_hash("x")) == 64 and normalize("ＡＢＣ") == "abc"  # NFKC


def test_lexical_tokens_lowercase_stopword_stem():
    assert lexical_tokens("The Provisioning of tenants is running") == ["provis", "tenant", "run"]


# ---- chunking ---------------------------------------------------------------------------------
def words(n: int) -> str:
    return " ".join(f"w{i}" for i in range(n))


def test_short_text_is_one_chunk():
    cs = chunk_text(words(100), word_tokenizer())
    assert len(cs) == 1 and cs[0].n_tokens == 100


def test_window_is_510_content_tokens_plus_two_specials_and_overlap_is_64():
    text = words(2000)
    cs = chunk_text(text, word_tokenizer())
    assert all(c.n_tokens <= 510 for c in cs) and cs[0].n_tokens == 510
    # overlap of exactly 64 tokens between consecutive chunks
    a, b = cs[0].text.split(), cs[1].text.split()
    assert a[-64:] == b[:64] and a[-65] != b[0]


def test_every_token_is_covered_and_text_is_exact():
    text = words(1700)
    cs = chunk_text(text, word_tokenizer())
    for c in cs:
        assert text[c.start_char : c.end_char] == c.text
    covered = {t for c in cs for t in c.text.split()}
    assert covered == set(text.split())
    assert cs[-1].end_char == len(text)


def test_no_redundant_tail_chunk():
    cs = chunk_text(words(510), word_tokenizer())
    assert len(cs) == 1  # exactly one full window: no trailing chunk wholly inside it


def test_empty_text_and_bad_params():
    assert chunk_text("   ", word_tokenizer()) == []
    with pytest.raises(ValueError):
        chunk_text("a b", word_tokenizer(), size=60, overlap=64)


def test_chunking_is_deterministic():
    t = words(1200)
    assert chunk_text(t, word_tokenizer()) == chunk_text(t, word_tokenizer())


# ---- BM25 -------------------------------------------------------------------------------------
DOCS = [
    "tenant provisioning steps create namespace",
    "subscription tier enterprise growth starter",
    "maintenance window sunday utc notice",
    "backup retention days region",
    "tenant tenant tenant namespace",
    "enterprise contract service level defined only in contract",
]


def test_bm25_matches_rank_bm25_oracle_exactly():
    toks = [lexical_tokens(d) for d in DOCS]
    ours = Bm25Index.build(toks, k1=1.25, b=0.75)
    ref = BM25Okapi(toks, k1=1.25, b=0.75)
    for q in [
        "tenant namespace",
        "enterprise contract",
        "maintenance sunday",
        "backup retention region days",
    ]:
        qt = lexical_tokens(q)
        expected = ref.get_scores(qt)
        got = {h.doc: h.score for h in ours.search(qt)}
        for i, e in enumerate(expected):
            assert math.isclose(got.get(i, 0.0), e, rel_tol=1e-9, abs_tol=1e-12), (q, i)


def test_bm25_only_touches_matching_docs_and_orders_by_score():
    ix = Bm25Index.build([lexical_tokens(d) for d in DOCS])
    hits = ix.search(lexical_tokens("tenant"))
    assert [h.doc for h in hits][0] == 4 and {h.doc for h in hits} == {0, 4}
    assert ix.search(["nonexistentterm"]) == [] and ix.search([]) == []


def test_bm25_topk_cap_and_json_roundtrip():
    toks = [["common", f"u{i}"] for i in range(80)]
    ix = Bm25Index.build(toks)
    assert len(ix.search(["common"], top_k=50)) == 50
    again = Bm25Index.from_json(ix.to_json())
    assert [(h.doc, h.score) for h in again.search(["u7", "common"])] == [
        (h.doc, h.score) for h in ix.search(["u7", "common"])
    ]


# ---- HNSW -------------------------------------------------------------------------------------
def unit_vectors(n: int, d: int = 32, seed: int = 0) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=(n, d)).astype(np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def test_hnsw_self_retrieval_and_cosine_range():
    vecs = unit_vectors(300)
    ix = HnswIndex()
    ix.build(vecs)
    assert ix.size == 300
    hits = [ix.search(vecs[i], 5, 64)[0] for i in range(0, 300, 10)]
    assert all(h[0] == i for h, i in zip(hits, range(0, 300, 10), strict=True))
    assert all(abs(h[1] - 1.0) < 1e-4 for h in hits)
    assert all(-1.001 <= s <= 1.001 for _, s in ix.search(vecs[0], 50, 64))


def test_hnsw_recall_at_50_against_brute_force():
    vecs, q = unit_vectors(2000, 64, 1), unit_vectors(20, 64, 2)
    ix = HnswIndex()
    ix.build(vecs)
    r = []
    for v in q:
        truth = set(np.argsort(-(vecs @ v))[:50])
        r.append(len(truth & {i for i, _ in ix.search(v, 50, 64)}) / 50)
    assert np.mean(r) > 0.9  # sanity bound for the index, not a KPI claim


def test_hnsw_save_load_and_deterministic_build(tmp_path):
    vecs = unit_vectors(200)
    a, b = HnswIndex(), HnswIndex()
    a.build(vecs)
    b.build(vecs)
    a.save(tmp_path / "a.faiss")
    b.save(tmp_path / "b.faiss")
    assert (tmp_path / "a.faiss").read_bytes() == (tmp_path / "b.faiss").read_bytes()
    c = HnswIndex()
    c.load(tmp_path / "a.faiss")
    assert c.search(vecs[3], 3, 64) == a.search(vecs[3], 3, 64)


def test_hnsw_defaults_match_design():
    ix = HnswIndex()
    ix.build(unit_vectors(10))
    assert (ix.m, ix.ef_construction) == (32, 200)
    ix.search(unit_vectors(1)[0], 5, 64)
    assert ix._ix.hnsw.efSearch == 64  # ef is actually applied


def test_empty_index_and_factory():
    assert HnswIndex().search(unit_vectors(1)[0], 5, 64) == []
    assert isinstance(make_index("hnsw"), HnswIndex)
    with pytest.raises(NotImplementedError):
        make_index("ivfpq")
    with pytest.raises(NotImplementedError):
        IvfPqIndex()
    with pytest.raises(ValueError):
        make_index("annoy")


# ---- RRF --------------------------------------------------------------------------------------
def test_rrf_hand_computed_values():
    out = fuse([("a", 9.0), ("b", 5.0), ("c", 1.0)], [("b", 0.9), ("d", 0.8), ("a", 0.7)])
    by = {f.chunk_hash: f for f in out}
    assert math.isclose(by["a"].rrf, 1 / 61 + 1 / 63)
    assert math.isclose(by["b"].rrf, 1 / 62 + 1 / 61)
    assert math.isclose(by["c"].rrf, 1 / 63) and math.isclose(by["d"].rrf, 1 / 62)
    assert [f.chunk_hash for f in out] == ["b", "a", "d", "c"]
    assert by["b"].bm25_score == 5.0 and by["b"].cosine == 0.9 and by["c"].cosine is None


def test_rrf_dedup_and_tie_break_by_cosine_then_hash():
    # x and y both rank 1 in one list only: equal rrf; higher cosine wins; then lower hash
    out = fuse([("y", 1.0)], [("x", 0.5)])
    assert [f.chunk_hash for f in out] == ["x", "y"]  # x has a cosine, y has none
    out = fuse([("b", 1.0)], [("a", 0.5)])
    assert [f.chunk_hash for f in out] == ["a", "b"]
    out = fuse([("b", 1.0), ("a", 0.9)], [])
    assert [f.chunk_hash for f in out] == ["b", "a"]  # rrf decides before hash
    assert len(fuse([("a", 1), ("a", 0.5)], [("a", 0.4)])) == 1  # repeated hash collapses


def test_rrf_pool_cap_and_normalisation():
    out = fuse(
        [(f"h{i:03d}", 100 - i) for i in range(50)],
        [(f"g{i:03d}", 1.0 - i / 100) for i in range(50)],
    )
    assert len(out) == 40
    assert out[0].norm == 1.0 and out[-1].norm == 0.0
    assert all(0 <= f.norm <= 1 for f in out)
    assert fuse([], []) == [] and fuse([("a", 1)], [])[0].norm == 1.0
