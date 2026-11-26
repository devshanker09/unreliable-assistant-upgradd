"""Deterministic abstention (design.md §5.5, FR-07, A-13, A-26).

If the cross-encoder's top sigmoid score is <= 0.42 (exactly 0.42 abstains, A-13) the LLM is
skipped and this fixed text is returned. ``emit_ms`` measures A-26's definition: from "top score
available" to "response emitted". It is reported, not asserted against 90 ms in unit tests; the
KPI is NOT MEASURED until a stored run artifact exists (design §13.6).

The template states no figures, commitments or document content (CLAUDE.md rules 1 and 2).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

THRESHOLD = 0.42
ABSTENTION_TEXT = (
    "The available documentation does not cover this question. "
    "Please contact the owning team or check the contract."
)


@dataclass(frozen=True)
class Abstention:
    text: str
    emit_ms: float


def is_abstain(top_score: float, threshold: float = THRESHOLD) -> bool:
    return not top_score > threshold


def abstention_from(score_ready_at: float) -> Abstention:
    """Build the response; ``score_ready_at`` is a ``time.perf_counter()`` reading."""
    text = ABSTENTION_TEXT
    return Abstention(text, (time.perf_counter() - score_ready_at) * 1000.0)
