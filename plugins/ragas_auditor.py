"""``ragas_auditor`` (POST_EXECUTION, design.md §7.1, §11, A-44): post-response RAGAS sampling.

Runs after the response was sent, on a configurable sample, and never blocks or alters the response.
The judge (RAGAS with an OpenRouter LLM judge) is injected; with no judge, or when it fails, the
score is recorded as MISSING -- never as passing. ``min_faithfulness`` (0.92) is the Blueprint
threshold: a scored sample below it is flagged and feeds the hallucination-surge alert (§20).

No RAGAS run has been executed in this repository: the judge is a seam (``eval.ragas_run`` holds
the unexecuted RAGAS integration).
"""

from __future__ import annotations

import logging
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from observability import metrics, tracing
from plugins.specs import hookimpl

log = logging.getLogger("plugins.ragas_auditor")


@dataclass(frozen=True)
class PostExecResult:
    """What the auditor sees: ids plus the answer and contexts for the judge. Nothing is logged."""

    request_id: str
    tenant_id: str
    status: str
    question: str
    answer: str | None
    contexts: tuple[str, ...]


@dataclass(frozen=True)
class AuditSample:
    request_id: str
    tenant_id: str
    faithfulness: float | None  # None = MISSING (not a pass)
    below_threshold: bool
    reason: str  # "scored" | "no_judge" | "judge_failed" | "skipped_status"


Judge = Callable[[PostExecResult], float | None]


class RagasAuditor:
    def __init__(
        self,
        min_faithfulness: float = 0.92,
        sample_rate: float = 0.1,
        judge: Judge | None = None,
        rng: Callable[[], float] = random.random,
        keep: int = 500,
    ) -> None:
        if not 0.0 <= sample_rate <= 1.0:
            raise ValueError("sample_rate must be within [0, 1]")
        self.min_faithfulness, self.sample_rate = min_faithfulness, sample_rate
        self.judge, self._rng = judge, rng
        self.samples: deque[AuditSample] = deque(maxlen=keep)

    @hookimpl
    def post_execution(self, result: Any) -> None:
        if not isinstance(result, PostExecResult) or self._rng() >= self.sample_rate:
            return
        if result.status != "ANSWERED" or result.answer is None:
            return  # abstentions and rejections have nothing to judge
        with tracing.span("hook.post.ragas", request=result.request_id, tenant=result.tenant_id):
            score, reason = None, "no_judge"
            if self.judge is not None:
                try:
                    score, reason = self.judge(result), "scored"
                    if score is None:
                        reason = "judge_failed"
                except Exception as exc:  # an unavailable judge is missing data, not a pass
                    log.error("ragas_judge_failed", extra={"error": type(exc).__name__})
                    score, reason = None, "judge_failed"
        if score is not None:
            metrics.faithfulness(score, "ragas")
        self.samples.append(
            AuditSample(
                result.request_id, result.tenant_id, score,
                score is not None and score < self.min_faithfulness, reason,
            )
        )  # fmt: skip
