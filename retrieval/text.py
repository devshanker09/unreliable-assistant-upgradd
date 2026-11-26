"""Text normalization, chunk hashing and lexical tokenization (design.md §5.4).

``chunk_hash = SHA-256(normalized chunk text)``. Normalization is NFKC, lowercase, whitespace
collapsed. The stored chunk text is NOT normalized (it is shown and cited as written); only the
hash input is. Lexical tokenization (lowercase, stopwords, Porter stem) runs at ingest and for the
query; the corpus is never re-tokenized at query time.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from functools import lru_cache

from nltk.stem.porter import PorterStemmer

_WS = re.compile(r"\s+")
_WORD = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset(
    "a an and are as at be but by for from has have he her his i if in into is it its no not of on "
    "or our she so such that the their them then there these they this to was we were what when "
    "where which who will with you your".split()
)
_STEM = PorterStemmer()


def normalize(text: str) -> str:
    return _WS.sub(" ", unicodedata.normalize("NFKC", text)).strip().lower()


def chunk_hash(text: str) -> str:
    return hashlib.sha256(normalize(text).encode()).hexdigest()


@lru_cache(maxsize=50_000)
def _stem(word: str) -> str:
    return _STEM.stem(word)


def lexical_tokens(text: str) -> list[str]:
    return [_stem(w) for w in _WORD.findall(normalize(text)) if w not in STOPWORDS]
