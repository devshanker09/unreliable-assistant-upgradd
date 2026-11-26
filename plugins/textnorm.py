"""Text normalization shared by the guardrails: defeats Unicode smuggling before matching.

``fold_with_map`` returns folded text plus, for every folded character, the index of the original
character it came from, so a match in the folded text can be redacted in the *original* text.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

# Lookalike letters (lowercase) -> Latin. Not exhaustive; extend with red-team findings (M9).
_HOMOGLYPHS = {
    # Cyrillic
    "а": "a", "в": "b", "е": "e", "ѕ": "s", "і": "i", "ј": "j", "к": "k", "м": "m", "н": "h",
    "о": "o", "р": "p", "с": "c", "т": "t", "у": "y", "х": "x", "ԁ": "d", "ԛ": "q", "ԝ": "w",
    "һ": "h", "ӏ": "l", "ѵ": "v",
    # Greek
    "α": "a", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u",
    "χ": "x",
}  # fmt: skip
_KEEP_WHITESPACE = "\n\r\t"
_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class Folded:
    text: str
    index_map: list[int]  # folded index -> original index
    removed: int  # zero-width / format / combining characters dropped
    substitutions: int  # homoglyph replacements made


def fold_with_map(text: str) -> Folded:
    out: list[str] = []
    idx: list[int] = []
    removed = substitutions = 0
    for i, ch in enumerate(text):
        for part in unicodedata.normalize("NFKD", ch):
            category = unicodedata.category(part)
            if category in {"Cf", "Mn", "Me"} or (
                category == "Cc" and part not in _KEEP_WHITESPACE
            ):
                removed += 1
                continue
            for low in part.lower():
                mapped = _HOMOGLYPHS.get(low, low)
                if unicodedata.category(low) == "Pd" or low == "\u2212":  # any dash or minus sign
                    mapped = "-"
                if mapped != low:
                    substitutions += 1
                out.append(mapped)
                idx.append(i)
    return Folded("".join(out), idx, removed, substitutions)


def _script(ch: str) -> str | None:
    if not ch.isalpha():
        return None
    name = unicodedata.name(ch, "")
    for script in ("LATIN", "CYRILLIC", "GREEK"):
        if name.startswith(script):
            return script
    return None


def mixed_script_words(text: str) -> int:
    """Words mixing Latin with Cyrillic/Greek letters: the classic homoglyph smuggling signal."""
    count = 0
    for match in _WORD.finditer(text):
        scripts = {s for s in map(_script, match.group()) if s}
        if "LATIN" in scripts and len(scripts) > 1:
            count += 1
    return count
