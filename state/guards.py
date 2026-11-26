"""Content guards shared by session facts and audit payloads: PII and credential detection."""

from __future__ import annotations

import re

from plugins.base import PluginRejection
from plugins.pii_redactor import PiiRedactor

_PII = PiiRedactor()

# Credential shapes that must never be persisted. Pattern based; not exhaustive (documented).
_SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"),  # OpenAI/OpenRouter style keys
    re.compile(r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*"),  # JWT
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{16,}"),
    re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*\S{6,}"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s/:@]+:[^\s/@]+@"),  # URL with credentials
]


def find_pii(text: str) -> list[str]:
    """Kinds of PII detected (e.g. EMAIL, PHONE, SSN). Fails closed: oversize input is a hit."""
    try:
        return [f.kind for f in _PII.redact(text).findings]
    except PluginRejection:
        return ["INPUT_TOO_LONG"]


def has_secret(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_PATTERNS)
