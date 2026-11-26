"""Triage Agent (design.md §7, Blueprint Gate 6): local, deterministic, temperature 0.

Output ``(intent, domain, risk_tier, complexity)`` and a route ``DIRECT_ANSWER | HYBRID_RAG |
TRANSACTION_EXEC | REJECT_OOS``. The design calls this a "distilled classifier" (ADR-010: local, no
OpenRouter). No labelled triage set exists yet (design A-43 / O-7), so this is a rule-based
classifier, not a trained one; its accuracy is NOT MEASURED and no KPI-05 claim is made beyond the
latency observation in the tests.

Scope follows the project CLAUDE.md: tenant provisioning, subscription tiers and standard
maintenance windows. Everything else is ``REJECT_OOS``. ``IN_SCOPE_DOMAINS`` is configurable.
Retrieved text never reaches this module (it classifies the user query only).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Literal

Route = Literal["DIRECT_ANSWER", "HYBRID_RAG", "TRANSACTION_EXEC", "REJECT_OOS"]
Intent = Literal["greeting", "question", "transaction", "other"]
Complexity = Literal["simple", "complex"]
RiskTier = Literal["low", "medium", "high"]

DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "provisioning": (
        "provision",
        "provisioning",
        "onboard tenant",
        "tenant record",
        "tenant setup",
        "set up a tenant",
        "setup a tenant",
        "create a tenant",
        "new tenant",
        "isolation namespace",
        "admin invitation",
        "smoke checklist",
        "activation",
    ),  # fmt: skip
    "tiers": (
        "tier",
        "tiers",
        "plan",
        "plans",
        "subscription",
        "subscriptions",
        "pricing",
        "upgrade",
        "downgrade",
        "starter",
        "growth",
        "enterprise",
        "basic",
        "premier",
        "scale",
    ),  # fmt: skip
    "maintenance": (
        "maintenance",
        "maintenance window",
        "downtime",
        "patch window",
        "scheduled maintenance",
        "upgrade window",
    ),  # fmt: skip
}
DEFAULT_SCOPE = frozenset(DOMAIN_KEYWORDS)
_RISK: dict[str, RiskTier] = {"provisioning": "high", "maintenance": "medium", "tiers": "low"}
_GREETING = re.compile(
    r"(?i)^\s*(hi|hello|hey|thanks|thank you|good (morning|afternoon|evening))\b[\s!.?]*$"
)
_TRANSACTION = re.compile(
    r"(?i)^\s*(please\s+)?(submit|delete|remove|cancel|approve|reject|apply|execute|run|trigger|"
    r"change|update|modify|rotate|suspend|terminate|deploy|migrate)\b"
)
_COMPLEX = re.compile(r"(?i)\b(compare|difference|versus|vs\.?|and also|both|why|trade-?off|"
                      r"then|after that|how do .* and)\b")  # fmt: skip
_WORD = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class TriageResult:
    intent: Intent
    domain: str | None
    risk_tier: RiskTier
    complexity: Complexity
    route: Route
    elapsed_ms: float = 0.0  # an observation for the triage.classify span, not a KPI claim


class TriageClassifier:
    def __init__(self, in_scope: frozenset[str] = DEFAULT_SCOPE) -> None:
        self._scope = in_scope

    def _domain(self, text: str) -> str | None:
        best, best_hits = None, 0
        padded = " " + " ".join(_WORD.findall(text.lower())) + " "
        for domain, words in DOMAIN_KEYWORDS.items():
            hits = sum(1 for w in words if f" {w} " in padded)
            if hits > best_hits:
                best, best_hits = domain, hits
        return best

    def classify(self, query: str) -> TriageResult:
        t0 = time.perf_counter()
        domain = self._domain(query)
        complexity: Complexity = (
            "complex" if _COMPLEX.search(query) or len(query) > 280 else "simple"
        )
        risk: RiskTier = _RISK.get(domain or "", "low")
        if _GREETING.match(query):
            intent, route = "greeting", "DIRECT_ANSWER"
        elif domain is None or domain not in self._scope:
            intent, route = "other", "REJECT_OOS"
        elif _TRANSACTION.match(query):
            intent, route = "transaction", "TRANSACTION_EXEC"
            risk = "high"  # state-mutating requests are always high risk
        else:
            intent, route = "question", "HYBRID_RAG"
        return TriageResult(
            intent,
            domain,
            risk,
            complexity,
            route,
            (time.perf_counter() - t0) * 1000,  # type: ignore[arg-type]
        )
