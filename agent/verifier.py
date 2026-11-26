"""Verification Subagent, in-path part (design.md §7.1, Blueprint Gates 7/8/12).

Independent context: it sees only the user query, the draft and the retrieved chunks (with ids) --
never the generator's reasoning, tool history or system prompt. Steps: claim extraction (sentences,
cap 12) -> claim-to-chunk NLI -> ``nli_support_ratio`` -> ``relevance_score`` -> decision.

APPROVE only if ``contradicted == 0`` and ``nli_support_ratio >= 0.92`` and ``relevance_score >=
0.90`` (Blueprint values, never loosened); strict mode needs every claim supported. Fail-closed: a
missing model, an error or a timeout is a veto. The rejected draft is never returned or logged.

Decisions that are mine ([R]) and recorded in the README:
* A claim with no citation marker is counted UNSUPPORTED (the design's step 2 says each claim must
  carry a citation; step 3's "all four if uncited" fallback is not used -- stricter, safe side).
* ``tau_ent`` (0.90) and ``tau_con`` (0.50) are UNCALIBRATED defaults (A-43 is open).
* Premises are the cited chunk and each of its sentences (see ``premises_of``).
* Relevance is the cosine of the local bi-encoder between query and answer; whether 0.90 on that
  scale is reachable has to be measured (A-43), so it can make this gate abstain often.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent.nli import NliScorer
from harness.loop import Answer, LoopContext, Verdict
from observability import metrics
from observability.tracing import span

log = logging.getLogger("agent.verifier")

MIN_FAITHFULNESS = 0.92  # Blueprint min_faithfulness
MIN_RELEVANCE = 0.90  # Blueprint answer-relevancy threshold
MAX_CLAIMS = 12  # [A]
_SENT = re.compile(r"(?<=[.!?])\s+|\n+")
_CITE = re.compile(r"\[([A-Za-z0-9_.\-]{1,128})\]")
_LIST_PREFIX = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+")


MAX_SENTENCES_PER_CHUNK = 24  # bounds the NLI batch (latency) for very long chunks


def premises_of(text: str) -> list[str]:
    """The whole chunk plus each of its sentences. Measured on the real model: a claim that a
    chunk states in one sentence scores ~0.99 entailment against that sentence but only ~0.77
    against the whole multi-sentence chunk, so sentence-level premises are needed. Support is the
    best entailment over the premises; a contradiction by any premise counts."""
    sentences = [x.strip() for x in _SENT.split(text) if x.strip()]
    sentences = sentences[:MAX_SENTENCES_PER_CHUNK]
    return [text, *sentences] if len(sentences) > 1 else [text]


class Relevance(Protocol):
    def similarity(self, query: str, answer: str) -> float: ...


class VerifyAudit(Protocol):
    async def record(self, tenant_id: str, event: dict[str, Any]) -> None: ...


@dataclass(frozen=True)
class Claim:
    text: str
    cited: tuple[str, ...]


@dataclass
class VerifyReport:
    ok: bool
    reason: str
    claims: int = 0
    supported: int = 0
    contradicted: int = 0
    nli_support_ratio: float | None = None
    relevance_score: float | None = None
    elapsed_ms: float = 0.0
    chunk_ids: list[str] = field(default_factory=list)


_TRAILING_MARKERS = re.compile(r"([.!?])((?:[ \t]*\[[A-Za-z0-9_.\-]{1,128}\])+)")


def extract_claims(draft: str) -> list[Claim]:
    """Sentences are claims. Citation markers written after the full stop ("... steps. [doc]")
    are moved inside their sentence first, so they stay attached to the claim they follow."""
    draft = _TRAILING_MARKERS.sub(lambda m: m.group(2) + m.group(1), draft)
    claims: list[Claim] = []
    for raw in _SENT.split(draft):
        cited = tuple(dict.fromkeys(_CITE.findall(raw)))
        text = re.sub(r"\s+([.!?])", r"\1", _LIST_PREFIX.sub("", _CITE.sub("", raw))).strip(" \t")
        if len(re.findall(r"[A-Za-z0-9]+", text)) >= 2:  # skip stray markers / one-word lines
            claims.append(Claim(text, cited))
    return claims


class VerificationSubagent:
    def __init__(
        self,
        nli: NliScorer | None,
        relevance: Relevance | None,
        *,
        tau_ent: float = 0.90,
        tau_con: float = 0.50,
        min_faithfulness: float = MIN_FAITHFULNESS,
        min_relevance: float = MIN_RELEVANCE,
        strict: bool = False,
        timeout_ms: float = 250.0,  # [R]: allocation is 60/90 ms; this is the fail-closed ceiling
        audit: VerifyAudit | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        # Thresholds may be raised, never lowered below the Blueprint values.
        if min_faithfulness < MIN_FAITHFULNESS or min_relevance < MIN_RELEVANCE:
            raise ValueError("thresholds looser than the Blueprint values are not allowed")
        self._nli, self._rel = nli, relevance
        self._tau_ent, self._tau_con = tau_ent, tau_con
        self._min_f, self._min_r, self.strict = min_faithfulness, min_relevance, strict
        self._timeout = timeout_ms / 1000.0
        self._audit, self._clock = audit, clock
        self.last_report: VerifyReport | None = None

    # ---------------------------------------------------------------- core (synchronous)
    def evaluate(self, query: str, draft: str, chunks: Sequence[dict[str, Any]]) -> VerifyReport:
        started = self._clock()

        def done(rep: VerifyReport) -> VerifyReport:
            rep.elapsed_ms = (self._clock() - started) * 1000
            return rep

        if self._nli is None or self._rel is None:
            return done(VerifyReport(False, "model_unavailable"))
        claims = extract_claims(draft)
        if not claims:
            return done(VerifyReport(False, "no_claims"))
        if len(claims) > MAX_CLAIMS:
            return done(VerifyReport(False, "too_many_claims", claims=len(claims)))
        by_source: dict[str, list[dict[str, Any]]] = {}
        for c in chunks:
            by_source.setdefault(str(c.get("source_id")), []).append(c)

        pairs: list[tuple[str, str]] = []
        owner: list[int] = []
        for i, claim in enumerate(claims):
            for source in claim.cited:
                for ch in by_source.get(source, []):
                    for premise in premises_of(str(ch["text"])):
                        pairs.append((premise, claim.text))
                        owner.append(i)
        with span("verify.nli", pairs=len(pairs), claims=len(claims)):
            probs = self._nli.score(pairs)

        supported = contradicted = 0
        for i in range(len(claims)):
            mine = [p for p, o in zip(probs, owner, strict=True) if o == i]
            if any(p.contradiction >= self._tau_con for p in mine):
                contradicted += 1
            elif any(p.entailment >= self._tau_ent for p in mine):
                supported += 1  # uncited or unmatched claims have no premise: unsupported
        ratio = supported / len(claims)
        with span("verify.relevance"):
            relevance = self._rel.similarity(query, draft)
        need = 1.0 if self.strict else self._min_f
        ok = contradicted == 0 and ratio >= need and relevance >= self._min_r
        reason = "approved" if ok else (
            "contradicted" if contradicted else "unsupported" if ratio < need else "irrelevant"
        )  # fmt: skip
        return done(
            VerifyReport(
                ok, reason, len(claims), supported, contradicted, ratio, relevance,
                chunk_ids=sorted({str(c.get("chunk_id", ""))[:64] for c in chunks}),
            )
        )  # fmt: skip

    # ---------------------------------------------------------------- loop interface
    async def verify(self, answer: Answer, ctx: LoopContext) -> Verdict:
        chunks = [c for o in ctx.observations for c in o.output.get("chunks", [])]
        try:
            report = await asyncio.wait_for(
                asyncio.to_thread(self.evaluate, ctx.query, answer.text, chunks), self._timeout
            )
        except Exception as exc:  # fail-closed: error or timeout is a veto
            log.error("verify_failed", extra={"error": type(exc).__name__})
            report = VerifyReport(False, "timeout" if isinstance(exc, TimeoutError) else "error")
        self.last_report = report
        if report.ok and report.nli_support_ratio is not None:
            metrics.faithfulness(report.nli_support_ratio, "nli")
        if self._audit is not None:
            try:  # best effort: IDs, scores and thresholds only -- no claim or document text
                await self._audit.record(
                    ctx.tenant_id,
                    {
                        "verdict": report.reason, "claims": report.claims,
                        "supported": report.supported, "contradicted": report.contradicted,
                        "support_ratio": report.nli_support_ratio,
                        "relevance": report.relevance_score, "chunk_ids": report.chunk_ids,
                        "tau_ent": self._tau_ent, "tau_con": self._tau_con,
                        "min_faithfulness": self._min_f, "min_relevance": self._min_r,
                        "strict": self.strict,
                        "nli_model": getattr(self._nli, "model_id", None),
                    },
                )  # fmt: skip
            except Exception as exc:
                log.error("verify_audit_failed", extra={"error": type(exc).__name__})
        return Verdict(report.ok, report.nli_support_ratio if report.ok else None)


class BiEncoderRelevance:
    """Cosine between the query and the answer with the local bge bi-encoder."""

    def __init__(self, embedder: Any) -> None:
        self._e = embedder

    def similarity(self, query: str, answer: str) -> float:
        q = self._e.embed_query(query)
        a = self._e.embed_passages([answer])[0]
        return float(max(0.0, min(1.0, (q * a).sum())))  # both L2-normalised
