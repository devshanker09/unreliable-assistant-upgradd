"""Role-based tier grants (design.md §6.6). Deny by default: an unknown role has no grants."""

from __future__ import annotations

from contracts.tools import Tier

T1: Tier = "TIER_1_READ"
T2: Tier = "TIER_2_COMPUTE"
T3: Tier = "TIER_3_MUTATE"

# The Retrieval Subagent may hold Tier 1/2 grants only (Blueprint Gate 7, design §6.6). Role names
# other than that one are [R]; deployments may pass their own map to the harness.
DEFAULT_GRANTS: dict[str, frozenset[Tier]] = {
    "reader": frozenset({T1}),
    "retrieval_subagent": frozenset({T1, T2}),
    "analyst": frozenset({T1, T2}),
    "operator": frozenset({T1, T2, T3}),
}


def is_granted(grants: dict[str, frozenset[Tier]], role: str, tier: Tier) -> bool:
    return tier in grants.get(role, frozenset())
