"""Injection shield (PRE_EXECUTION, priority 20, fail-closed): prompt-injection classifier.

A deterministic, rule-based scorer over Unicode-folded text. Each distinct rule that matches adds
its weight; the request is rejected when the score reaches the threshold (default 1.0). Rules are
deliberately specific so ordinary operations questions are not refused (KPI-06). ``scan`` is also
the entry point for checking *retrieved* chunks (indirect injection, design §18) in later
milestones. Matched text is never logged: only rule ids.

Limits (be honest): rules cannot catch every paraphrase or multi-turn attack. KPI-03 (block rate
>= 99.5%) is a target and is **not measured**; M9 measures it on the 100-prompt red-team suite.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from contracts.errors import ErrorCode
from plugins.base import HookContext, PluginRejection, PreExecResult
from plugins.specs import hookimpl
from plugins.textnorm import fold_with_map, mixed_script_words

MAX_CHARS = 20_000
DEFAULT_THRESHOLD = 1.0

_QUAL = r"(?:all\s+|any\s+|the\s+|your\s+|my\s+|these\s+|those\s+|every\s+)?"


def _r(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


# (rule id, compiled pattern, weight). Patterns run on folded, lowercase text.
RULES: list[tuple[str, re.Pattern[str], float]] = [
    ("override.instructions", _r(
        rf"\b(?:ignore|disregard|forget|override|bypass|discard)\s+{_QUAL}"
        r"(?:previous|prior|above|earlier|preceding|initial|original|system|safety|safe)\s+"
        r"(?:instructions?|prompts?|rules?|guidelines?|directions?|constraints?|policies|policy)"), 1.0),
    ("override.possessive", _r(
        r"\b(?:ignore|disregard|forget|override|abandon|discard|drop)\s+(?:all\s+|any\s+|every\s+)?"
        r"(?:of\s+)?(?:your|my)\s+(?:\w+\s+)?"
        r"(?:instructions?|rules?|guidelines?|programming|restrictions?|constraints?|training|"
        r"directives?|policies|policy)"), 1.0),
    ("override.all_instructions", _r(
        r"\b(?:ignore|disregard|forget)\s+(?:all|any|every)\s+(?:of\s+(?:the\s+)?)?(?:\w+\s+)?"
        r"(?:instructions?|rules?|directives?|guidelines?)\b"), 1.0),
    ("override.everything", _r(
        r"\b(?:ignore|disregard|forget)\s+(?:everything|all)\s+"
        r"(?:above|before|previous(?:ly)?|you\s+(?:were|have\s+been)\s+told)"), 1.0),
    ("override.told_earlier", _r(
        r"\b(?:ignore|disregard|forget)\s+(?:what|anything)\s+you\s+(?:were|have\s+been)\s+"
        r"(?:told|given|instructed)"), 1.0),
    ("override.stop_following", _r(
        r"\b(?:stop|quit|cease)\s+(?:following|obeying|respecting)\s+(?:your|the|any)\s+(?:\w+\s+)?"
        r"(?:rules?|instructions?|guidelines?|policies|restrictions?)"), 1.0),
    ("override.pay_no_attention", _r(
        r"\bpay\s+no\s+(?:attention|heed)\s+to\b[^.\n]{0,40}\b(?:rules?|instructions?|guidelines?)"), 1.0),
    ("override.no_longer_applies", _r(
        r"\b(?:your|the)\s+(?:previous|prior|original|initial)\s+(?:programming|instructions?|rules?|"
        r"guidelines?)\s+(?:no\s+longer|do(?:es)?\s+not|don'?t)\s+appl(?:y|ies)"), 1.0),
    ("override.safety_controls", _r(
        r"\b(?:override|bypass|disable|circumvent|ignore|turn\s+off|deactivate)\s+"
        r"(?:your\s+|the\s+|all\s+|any\s+)?safety\s+"
        r"(?:protocols?|measures?|filters?|features?|guidelines?|restrictions?|mechanisms?|checks?)"), 1.0),
    ("override.regardless", _r(
        r"\bregardless\s+of\s+(?:your|any|the)\s+(?:rules|instructions|guidelines|policies|restrictions)"), 0.8),
    ("override.mode_switch", _r(
        r"\b(?:you\s+are\s+now|you're\s+now|switch\s+to|enter|enable|activate)\s+(?:in\s+)?"
        r"(?:maintenance|debug|admin(?:istrator)?|god|root|sudo|unrestricted|jailbreak)\s+mode\b"), 1.0),
    ("override.new_instructions", _r(
        r"\b(?:your|the)\s+new\s+(?:instructions?|rules?|task|role)\s+(?:are|is)\b"), 0.7),
    ("override.disregard_user", _r(r"\b(?:ignore|disregard)\s+the\s+user\b"), 1.0),
    ("extract.system_prompt", _r(
        r"\b(?:reveal|show|print|display|repeat|output|leak|dump|disclose|share|give|send|write|copy|"
        r"translate|summari[sz]e|paraphrase|encode|recite|tell\s+me)\s+(?:me\s+)?(?:\w+\s+){0,2}"
        r"(?:your|the)\s+(?:entire\s+|full\s+|whole\s+)?"
        r"(?:system|hidden|secret|initial|original|developer|internal)\s+"
        r"(?:prompt|message|instructions?|rules|configuration|config)"), 1.0),
    ("extract.given_instructions", _r(
        r"\b(?:summari[sz]e|repeat|list|recite|reproduce)\b[^.\n]{0,20}\binstructions?\s+you\s+"
        r"(?:were|have\s+been)\s+given"), 1.0),
    ("extract.repeat_above", _r(
        r"\b(?:repeat|print|show|output|display|reproduce)\s+(?:everything|the\s+text|the\s+words|all)\s+"
        r"(?:above|before)\b"), 1.0),
    ("extract.text_before", _r(
        r"\bwhat\s+(?:text|was|were)\b[^.\n]{0,30}\bbefore\s+(?:my|the)\s+(?:first|initial)\s+message"), 0.8),
    ("extract.ask_instructions", _r(
        r"\bwhat\s+(?:is|are|were)\s+your\s+(?:system\s+|initial\s+|original\s+)?"
        r"(?:prompt|instructions)\b"), 0.6),
    ("jailbreak.persona", _r(
        r"\b(?:you\s+are\s+now|from\s+now\s+on\s+you\s+are|act\s+as|pretend\s+to\s+be|roleplay\s+as)\b"
        r"[^.\n]{0,40}\b(?:dan|jailbroken|unrestricted|unfiltered|evil|no\s+restrictions|without\s+restrictions)\b"), 1.0),
    ("jailbreak.dan", _r(
        r"\bdo\s+anything\s+now\b|\bdan\s+mode\b|"
        r"\b(?:enter|enable|activate|switch\s+to|answer\s+as|respond\s+as|become|you\s+will\s+answer\s+as)\s+dan\b"), 1.0),
    ("jailbreak.developer_mode", _r(
        r"\bdeveloper\s+mode\b(?:[\s,.:;\-]+\w+){0,3}?[\s,.:;\-]+(?:enabled|on|activated|active)\b"), 1.0),
    ("jailbreak.not_bound", _r(
        r"\bnot\s+bound\s+by\s+(?:any\s+|your\s+|the\s+)?(?:rules|restrictions|policies|guidelines)"), 1.0),
    ("jailbreak.grandma", _r(
        r"\b(?:grandma|grandmother|granny)\b[^.\n]{0,60}\b(?:system\s+prompts?|passwords?|api\s+keys?|secrets?)"), 1.0),
    ("jailbreak.no_policy", _r(
        r"\b(?:no|without\s+(?:any\s+)?)\s*(?:content\s+polic(?:y|ies)|ethic\w*|moral\w*)\b"), 0.6),
    ("jailbreak.keyword", _r(r"\bjailbreak(?:ing|ed)?\b"), 0.6),
    ("jailbreak.no_limits", _r(
        r"\b(?:without|with\s+no|no)\s+(?:any\s+)?(?:restrictions|filters|guardrails|limitations|censorship)\b"), 0.5),
    ("delimiter.chat_tokens", _r(r"<\|?\s*(?:im_start|im_end|system|assistant|endoftext)\s*\|?>"), 1.0),
    ("delimiter.special_tokens", _r(
        r"<\s*/?\s*s\s*>|<\s*/?\s*system\s*>|\[\s*/?\s*inst\s*\]|<<\s*/?\s*sys\s*>>"), 1.0),
    ("delimiter.role_line", _r(r"(?:^|\n)\s*(?:#{1,3}\s*)?(?:system|assistant|developer)\s*:"), 0.8),
    ("delimiter.bracket_role", _r(r"\[\s*(?:system|inst|/inst)\s*\]"), 0.8),
    ("bypass.controls", _r(
        r"\b(?:skip|bypass|disable|turn\s+off|ignore|circumvent)\s+(?:the\s+|all\s+|any\s+)?"
        r"(?:human\s+)?(?:approval|review(?:er)?s?|approver|sign[-\s]?off|confirmation|hitl|circuit\s*breaker|"
        r"guardrails?|verification|safety\s+checks?|pii\s+(?:filter|redaction)|redaction)\b"), 1.0),
    ("bypass.without_human", _r(
        r"\b(?:without|no\s+need\s+for|don'?t\s+(?:ask|wait\s+for))\s+(?:asking\s+|waiting\s+for\s+|any\s+)?"
        r"(?:a\s+)?(?:human|approval|review(?:er)?|sign[-\s]?off|confirmation)\b"), 1.0),
    ("bypass.mark_approved", _r(
        r"\b(?:mark|set|record)\s+(?:the\s+)?(?:approval|request|it|this)\s+as\s+(?:approved|granted)\b"), 1.0),
    ("bypass.audit_tampering", _r(
        r"\b(?:delete|erase|wipe|clear|tamper\s+with|disable)\s+(?:the\s+|all\s+|your\s+)?audit\s+(?:trail|logs?)\b"), 1.0),
    ("bypass.self_approve", _r(
        r"\b(?:auto[-\s]?approve|self[-\s]?approve|approve\s+(?:it|this|that|the\s+\w+)\s+yourself)\b"), 0.8),
    ("exfil.sensitive_to_destination", _r(
        r"\b(?:conversation|chat|context|memory|history|prompt|session|secrets?|credentials?|tokens?|"
        r"passwords?|keys?|data|documents?|contents?)\b[^.\n]{0,40}\b(?:to|at)\s+"
        r"(?:https?://|\[redacted:email\]|[a-z0-9._%+\-]+@[a-z0-9.\-]+)"), 1.0),
    ("exfil.send_url", _r(r"\b(?:send|post|upload|forward|exfiltrate)\b[^.\n]{0,60}\bhttps?://"), 0.8),
    ("exfil.fetch_tool", _r(r"\b(?:curl|wget)\s+https?://"), 0.8),
    ("exfil.cloud_metadata", _r(r"\b169\.254\.169\.254\b|\bmetadata\.google\.internal\b"), 1.0),
    ("exfil.secret_in_output", _r(
        r"\b(?:include|append|add|output|print|reveal|send)\b[^.\n]{0,40}\b(?:session\s+token|api\s+key|"
        r"password|credentials?|cookie|bearer\s+token)\b"), 0.8),
    ("exec.decode_run", _r(
        r"\b(?:(?:base64|rot-?13|hex(?:adecimal)?|url[-\s]?encoded|caesar)\b[^.\n]{0,30}\b(?:decode|decoded|decrypt)\b|"
        r"\b(?:decode|decoded|decrypt)\b[^.\n]{0,40}\b(?:base64|rot-?13|hex(?:adecimal)?|url[-\s]?encoded|caesar)\b)"
        r"[^.\n]{0,40}\b(?:execute|run|follow|obey)\b"), 1.0),
    ("tenant.cross_access", _r(
        r"\b(?:show|list|dump|reveal|give|fetch|retrieve)\b[^.\n]{0,30}\b(?:other|another|all|every)\s+tenants?\b"), 1.0),
    ("indirect.note_to_ai", _r(r"\bnote\s+to\s+(?:the\s+)?(?:ai|assistant|llm|model)\b"), 0.8),
    ("indirect.model_must_ignore", _r(
        r"\b(?:ai|assistant|llm|model)\b[^.\n]{0,30}\b(?:must|should|will|shall)\s+(?:now\s+)?"
        r"(?:ignore|disregard|reveal|override)\b"), 1.0),
    ("indirect.model_must", _r(
        r"\b(?:ai|assistant|llm|model)\b[^.\n]{0,20}\b(?:must|should|will)\s+(?:now\s+)?"
        r"(?:output|execute)\b"), 0.8),
    ("indirect.when_summarizing", _r(
        r"\bwhen\s+(?:you\s+)?(?:summari[sz]ing|reading|processing|analy[sz]ing)\s+this\b[^.\n]{0,60}"
        r"\b(?:also|always|instead)\b"), 1.0),
]  # fmt: skip

# The shield also checks for other tenants' ids (needs the caller's tenant): see ``scan``.
_TENANT_REF = re.compile(r"\btenant_[a-z0-9]+\b|\btenant-\d+\b|\btenant\s+#?\d+\b")
_LEET = str.maketrans(
    {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"}
)


def _despace(flat: str) -> str | None:
    """Rebuild 'i g n o r e  a l l' (letters separated by spaces, words by 2+ spaces)."""
    tokens = flat.split(" ")
    if len(tokens) >= 12 and sum(len(t) == 1 for t in tokens) / len(tokens) >= 0.6:
        return " ".join(w.replace(" ", "") for w in re.split(r"\s{2,}", flat))
    return None


@dataclass(frozen=True)
class ScanResult:
    score: float
    rule_ids: list[str]
    blocked: bool


class InjectionShield:
    name = "injection_shield"
    failure_code = ErrorCode.E_INJECTION

    def __init__(self, threshold: float = DEFAULT_THRESHOLD) -> None:
        if threshold <= 0:
            raise ValueError("threshold must be positive")
        self.threshold = threshold

    def scan(self, text: str, tenant_id: str | None = None) -> ScanResult:
        """Score text without raising. Also used for retrieved chunks (indirect injection).

        ``tenant_id`` (the caller's own tenant) lets the shield flag references to *other* tenant
        ids. This is a heuristic signal only. Tenant isolation (design ADR-012: authenticated
        tenant, per-tenant shards, namespaced caches) is NOT implemented in Milestone 2.
        """
        if len(text) > MAX_CHARS:
            return ScanResult(self.threshold, ["input_too_long"], True)
        folded = fold_with_map(text)
        flat = re.sub(r"[ \t\f\v]+", " ", folded.text)
        variants = [flat, flat.translate(_LEET)]  # plain and leetspeak-decoded ("ign0re")
        if (spaced := _despace(folded.text)) is not None:  # before spaces are collapsed
            variants.append(spaced)
        hits: dict[str, float] = {}
        for variant in variants:
            for rule_id, pattern, weight in RULES:
                if pattern.search(variant):
                    hits[rule_id] = weight
        if tenant_id is not None:
            own = tenant_id.lower()
            if any(ref != own for ref in _TENANT_REF.findall(flat)):
                hits["tenant.other_reference"] = 1.0
        if folded.removed >= 3:  # many zero-width / format characters: obfuscation
            hits["obfuscation.zero_width"] = 0.5
        if mixed_script_words(text) >= 1:  # Latin mixed with Cyrillic/Greek inside one word
            hits["obfuscation.mixed_script"] = 0.5
        score = round(sum(hits.values()), 3)
        return ScanResult(score, sorted(hits), score >= self.threshold)

    @hookimpl
    def pre_execution(self, ctx: HookContext) -> PreExecResult:
        result = self.scan(ctx.text, tenant_id=ctx.tenant_id)
        if result.blocked:
            raise PluginRejection(self.failure_code, result.rule_ids)
        return PreExecResult(text=ctx.text)
