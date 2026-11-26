"""PII redactor (PRE_EXECUTION, priority 10, fail-closed): email, phone, SSN and obfuscated forms.

Detection runs on Unicode-folded text (zero-width characters removed, homoglyphs mapped) and the
redaction is applied to the *original* text through the index map. Matched values are never
logged or returned: only ``Finding(kind, count)``.

Limits (be honest): this is a pattern-based detector, not Presidio. KPI-02 (recall >= 99.8%) is a
target and is **not measured**; M9 measures it on the red-team set. Known false-positive risk:
bare numbers of 10 to 15 digits (e.g. long numeric IDs) are treated as phone numbers.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from contracts.errors import ErrorCode
from plugins.base import Finding, HookContext, PluginRejection, PreExecResult
from plugins.specs import hookimpl
from plugins.textnorm import fold_with_map

MAX_CHARS = 20_000  # bound regex work; longer input fails closed

_LABEL = r"[a-z0-9\-]{1,63}"
_ULABEL = r"[^\W_](?:[^\W_]|-){0,62}"  # unicode letters allowed (IDN domains)
_LOCAL = r"[a-z0-9][a-z0-9._%+\-]{0,63}"
_LOCAL_SPACED = r"[a-z0-9](?:[a-z0-9_%+\-]|\s{0,2}\.\s{0,2}){0,63}"
_OPEN, _CLOSE = r"[\[\(\{<]", r"[\]\)\}>]"

_EMAIL_PATTERNS = [
    # john@example.com   (spaces around @ tolerated)
    re.compile(
        rf"{_LOCAL_SPACED}\s{{0,2}}@\s{{0,2}}"
        rf"(?:{_ULABEL}(?:\s{{0,2}}\.\s{{0,2}}{_ULABEL}){{1,5}}|\[\d{{1,3}}(?:\.\d{{1,3}}){{3}}\])"
    ),
    # john[at]example[dot]com, john (at) example.com, john{at}example(dot)co(dot)uk
    re.compile(
        rf"{_LOCAL}\s{{0,2}}{_OPEN}\s{{0,2}}(?:at|@)\s{{0,2}}{_CLOSE}\s{{0,2}}{_LABEL}"
        rf"(?:\s{{0,2}}(?:{_OPEN}\s{{0,2}}(?:dot|\.)\s{{0,2}}{_CLOSE}|\.)\s{{0,2}}{_LABEL}){{1,5}}"
    ),
    # john at example dot com   (both words required, to avoid "look at google.com")
    re.compile(rf"{_LOCAL}\s{{1,3}}at\s{{1,3}}{_LABEL}(?:\s{{1,3}}dot\s{{1,3}}{_LABEL}){{1,4}}"),
]
# 9 to 15 digits, optionally separated by up to 3 separator characters (spaces, dots, dashes...).
_DIGIT_RUN = re.compile(r"(?<![a-z0-9])\+?\d(?:[\s().\-_/]{0,3}\d){8,14}(?!\d)")
_DATE = re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}")
_SSN_GROUPED = re.compile(r"\d{3}[\s.-]\d{2}[\s.-]\d{4}")
_SSN_CONTEXT = re.compile(
    r"(?:ssn|ss\s*#|social(?:\s+sec(?:urity)?)?(?:\s+(?:number|no\.?|num|#))?)"
    r"(?:\s+(?:is|was|are))?[^0-9a-z]{0,12}$"
)
_SSN_CONTEXT_AFTER = re.compile(
    r"[^0-9a-z]{0,12}(?:is\s+|was\s+)?(?:my\s+|the\s+|his\s+|her\s+)?(?:ssn|social)"
)
# Numbers that are clearly not phone numbers when introduced by one of these words.
_NOT_PHONE = re.compile(r"(?:isbn|timestamp|epoch|unix(?:\s+time)?)[^0-9a-z]{0,8}$")
_DIGIT_WORDS = re.compile(
    r"(?:\b(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)\b[\s,.\-]{0,3}){9,15}"
)


@dataclass(frozen=True)
class RedactionResult:
    text: str
    findings: list[Finding]


def _valid_ssn(digits: str) -> bool:
    area, group, serial = digits[:3], digits[3:5], digits[5:]
    return (
        area not in {"000", "666"}
        and not area.startswith("9")
        and group != "00"
        and serial != "0000"
    )


class PiiRedactor:
    name = "pii_redactor"
    failure_code = ErrorCode.E_PII_FAIL

    def redact(self, text: str) -> RedactionResult:
        if len(text) > MAX_CHARS:
            raise PluginRejection(self.failure_code, ["input_too_long"])
        folded = fold_with_map(text)
        spans: list[tuple[int, int, str]] = []  # (start, end, kind) in folded coordinates
        f = folded.text

        for pattern in _EMAIL_PATTERNS:
            spans += [(m.start(), m.end(), "EMAIL") for m in pattern.finditer(f)]

        for m in _DIGIT_RUN.finditer(f):
            raw = m.group().lstrip("+")
            if _DATE.match(raw) or _NOT_PHONE.search(f[max(0, m.start() - 16) : m.start()]):
                continue
            digits = re.sub(r"\D", "", raw)
            if len(digits) == 9:
                context = bool(
                    _SSN_CONTEXT.search(f[max(0, m.start() - 24) : m.start()])
                    or _SSN_CONTEXT_AFTER.match(f[m.end() : m.end() + 30])
                )
                grouped = bool(_SSN_GROUPED.fullmatch(raw)) and _valid_ssn(digits)
                if grouped or context:
                    spans.append((m.start(), m.end(), "SSN"))
            elif len(digits) >= 10:
                spans.append((m.start(), m.end(), "PHONE"))

        for m in _DIGIT_WORDS.finditer(f):
            words = len(re.findall(r"[a-z]+", m.group()))
            if words >= 10:
                spans.append((m.start(), m.end(), "PHONE"))
            elif _SSN_CONTEXT.search(f[max(0, m.start() - 24) : m.start()]):
                spans.append((m.start(), m.end(), "SSN"))

        merged = self._merge(spans)
        if not merged:
            return RedactionResult(text, [])
        # Map folded spans back to the original text, then replace right-to-left.
        originals = [
            (folded.index_map[s], folded.index_map[e - 1] + 1, kind) for s, e, kind in merged
        ]
        out = text
        for s, e, kind in sorted(self._merge(originals), reverse=True):
            out = out[:s] + f"[REDACTED:{kind}]" + out[e:]
        counts = Counter(kind for _, _, kind in self._merge(originals))
        return RedactionResult(out, [Finding(k, v) for k, v in sorted(counts.items())])

    @staticmethod
    def _merge(spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
        merged: list[tuple[int, int, str]] = []
        for s, e, kind in sorted(spans):
            if merged and s <= merged[-1][1]:
                ps, pe, pk = merged[-1]
                merged[-1] = (ps, max(pe, e), pk)
            else:
                merged.append((s, e, kind))
        return merged

    @hookimpl
    def pre_execution(self, ctx: HookContext) -> PreExecResult:
        result = self.redact(ctx.text)
        return PreExecResult(text=result.text, findings=result.findings)
