"""Token-window chunking (design.md §5.1, §5.4): 512 tokens, overlap 64, bi-encoder tokenizer.

Interpretation (recorded as a clarification, not a design change): the 512 budget includes the two
special tokens ([CLS], [SEP]) the model adds, so a window holds ``size - 2`` content tokens. That
keeps every chunk inside the model's 512 limit with no silent truncation. Overlap is counted in
content tokens. Chunk text is sliced from the original string by token offsets, so it is exact.
"""

from __future__ import annotations

from dataclasses import dataclass

from tokenizers import Tokenizer

CHUNK_TOKENS = 512
OVERLAP_TOKENS = 64
SPECIAL_TOKENS = 2


@dataclass(frozen=True)
class RawChunk:
    text: str
    start_char: int
    end_char: int
    n_tokens: int  # content tokens


def chunk_text(
    text: str,
    tokenizer: Tokenizer,
    size: int = CHUNK_TOKENS,
    overlap: int = OVERLAP_TOKENS,
) -> list[RawChunk]:
    window = size - SPECIAL_TOKENS
    if window <= overlap or overlap < 0:
        raise ValueError("chunk size must exceed overlap")
    enc = tokenizer.encode(text, add_special_tokens=False)
    offsets = [o for o in enc.offsets]
    n = len(offsets)
    if n == 0:
        return []
    out: list[RawChunk] = []
    step = window - overlap
    i = 0
    while True:
        j = min(i + window, n)
        s, e = offsets[i][0], offsets[j - 1][1]
        out.append(RawChunk(text[s:e], s, e, j - i))
        if j >= n:
            break
        i += step
    return out
