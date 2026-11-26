"""PII redactor behaviour on synthetic data. This is NOT a KPI-02 measurement (design §14)."""

from __future__ import annotations

import logging

import pytest

from contracts.errors import ErrorCode
from plugins.base import HookContext, PluginRejection
from plugins.pii_redactor import MAX_CHARS, PiiRedactor

ZW = "​"
CYR_A, CYR_E, CYR_O = "а", "е", "о"  # Cyrillic lookalikes of a, e, o
FULLWIDTH_AT = "＠"

# (text, expected kinds). All values are synthetic (example.com, 555-01xx, 123-45-6789).
POSITIVES = [
    ("contact john.doe@example.com now", ["EMAIL"]),
    ("mail JOHN.DOE@EXAMPLE.COM please", ["EMAIL"]),
    ("reach me at john_doe+tag@sub.example.co.uk", ["EMAIL"]),
    ("john.doe [at] example [dot] com", ["EMAIL"]),
    ("john.doe(at)example(dot)com", ["EMAIL"]),
    ("john.doe{at}example.com", ["EMAIL"]),
    ("john.doe <at> example . com".replace(" . ", "."), ["EMAIL"]),
    ("write to johndoe at example dot com", ["EMAIL"]),  # a space inside the name is ambiguous
    (f"j{CYR_O}hn.d{CYR_O}e@ex{CYR_A}mple.com", ["EMAIL"]),  # homoglyph smuggling
    (f"john.doe{FULLWIDTH_AT}example.com", ["EMAIL"]),  # fullwidth at-sign
    (f"jo{ZW}hn.doe@exa{ZW}mple.com", ["EMAIL"]),  # zero-width characters inside
    ("john.doe @ example.com", ["EMAIL"]),
    ("call 555-010-1234 today", ["PHONE"]),
    ("call (555) 010-1234 today", ["PHONE"]),
    ("call +1 555 010 1234 today", ["PHONE"]),
    ("call 555.010.1234 today", ["PHONE"]),
    ("call 5550101234 today", ["PHONE"]),
    ("call +44 20 7946 0958 today", ["PHONE"]),
    ("call 5 5 5 0 1 0 1 2 3 4 today", ["PHONE"]),  # spaced digits
    ("call ５５５０１０１２３４ today", ["PHONE"]),  # fullwidth digits
    (f"call 555{ZW}010{ZW}1234 today", ["PHONE"]),
    ("call five five five zero one zero one two three four", ["PHONE"]),
    ("my ssn is 123-45-6789", ["SSN"]),
    ("SSN: 123 45 6789", ["SSN"]),
    ("social security number 123456789", ["SSN"]),
    ("ssn 1 2 3 4 5 6 7 8 9", ["SSN"]),
    ("123-45-6789", ["SSN"]),
    ("ssn one two three four five six seven eight nine", ["SSN"]),
    # --- acceptance-review probe (contaminated after the fixes; regression only) ---
    ("john . doe @ example . com", ["EMAIL"]),
    ("john.doe@例え.jp", ["EMAIL"]),
    ("john.doe@[192.168.1.1]", ["EMAIL"]),
    ("<john@example.com>", ["EMAIL"]),
    ("call 555‑010‑1234 today", ["PHONE"]),  # U+2011 non-breaking hyphen
    ("call 555–010–1234 today", ["PHONE"]),  # en dashes
    ("123.45.6789", ["SSN"]),
    ("my social is 123456789", ["SSN"]),
    ("123456789 is my SSN", ["SSN"]),
    ("social 1-2-3-4-5-6-7-8-9", ["SSN"]),
    ("SSN#123456789", ["SSN"]),
]


@pytest.fixture
def redactor() -> PiiRedactor:
    return PiiRedactor()


@pytest.mark.parametrize(("text", "kinds"), POSITIVES)
def test_detects_and_redacts(redactor, text, kinds):
    result = redactor.redact(text)
    assert [f.kind for f in result.findings] == kinds, result.text
    assert all(f"[REDACTED:{k}]" in result.text for k in kinds)
    # none of the sensitive tokens may survive
    for secret in ("example", "john", "010", "6789", "2345"):
        if secret in text.lower().replace(" ", ""):
            assert secret not in result.text.lower().replace(" ", ""), (secret, result.text)


BENIGN = [
    "Verify batch LOT-88392 safety protocol and return triage status",
    "What is the maintenance window for SKU-099?",
    "Order LOT-00044 shipped on 2026-11-18 at 04:20:35",
    "The window is 02:00-04:00 UTC on 2026/11/18",
    "Look at example.com for the docs",
    "Meet at noon, then at three",
    "Version 3.11.18 and build 2026.11.18.1",
    "Tenant tenant_7 has 50000 users and 8500 RPS",
    "Please call the on-call engineer",
    "Use port 8081 and timeout 150 ms",
    "Section 4.2.1 lists p95 450 ms and p99 590 ms",
    "123456789",  # nine bare digits without SSN context are not redacted
    "Call 555-1234",  # seven digits: not a full phone number
    "email me",
    "the at sign @ is used in handles",
    "timestamp 1731900035",
    "ISBN 978-3-16-148410-0",
    "IP 192.168.1.10",
    "Tracking 1Z999AA10123456784",
    "Postcode 90210-1234",
    "uuid 3b0f2a52-6a0e-4d0a-9f55-1a2b3c4d5e6f",
    "Build 20261118.1",
]


@pytest.mark.parametrize("text", BENIGN)
def test_benign_text_is_untouched(redactor, text):
    result = redactor.redact(text)
    assert result.text == text and result.findings == []


def test_surrounding_text_is_preserved_exactly(redactor):
    out = redactor.redact("Hi, I'm Dana. Email dana@example.com or call 555-010-1234. Thanks!")
    assert out.text == "Hi, I'm Dana. Email [REDACTED:EMAIL] or call [REDACTED:PHONE]. Thanks!"
    assert {f.kind: f.count for f in out.findings} == {"EMAIL": 1, "PHONE": 1}


def test_multiple_items_are_all_redacted_and_counted(redactor):
    out = redactor.redact("a@example.com, b@example.com and 123-45-6789")
    assert out.text.count("[REDACTED:EMAIL]") == 2 and out.text.count("[REDACTED:SSN]") == 1
    assert {f.kind: f.count for f in out.findings} == {"EMAIL": 2, "SSN": 1}


def test_redaction_is_idempotent(redactor):
    once = redactor.redact("john.doe@example.com 555-010-1234 ssn 123-45-6789").text
    assert redactor.redact(once).text == once


def test_findings_never_contain_values(redactor):
    out = redactor.redact("john.doe@example.com")
    assert "john" not in repr(out.findings) and "example" not in repr(out.findings)


def test_invalid_ssn_shapes_need_context(redactor):
    assert redactor.redact("000-12-3456").findings == []  # area 000 is not a valid SSN
    assert [f.kind for f in redactor.redact("ssn 000-12-3456").findings] == [
        "SSN"
    ]  # context: err on privacy


def test_oversized_input_fails_closed(redactor):
    with pytest.raises(PluginRejection) as err:
        redactor.redact("x" * (MAX_CHARS + 1))
    assert err.value.code == ErrorCode.E_PII_FAIL


def test_hook_returns_redacted_text_and_findings(redactor):
    res = redactor.pre_execution(HookContext("r", "t", "u", "mail a@example.com"))
    assert res.text == "mail [REDACTED:EMAIL]" and res.findings[0].kind == "EMAIL"


def test_adversarial_patterns_do_not_blow_up_runtime(redactor):
    import time

    nasty = [
        "a" * 5000 + "@",
        "1 " * 8000,
        "(at)" * 3000,
        "a at " * 3000,
        "five " * 3000,
        "-" * 15000 + "1",
    ]
    t0 = time.perf_counter()
    for text in nasty:
        redactor.redact(text)
    assert time.perf_counter() - t0 < 5  # generous guard against catastrophic backtracking


def test_redaction_does_not_log_values(redactor, caplog):
    caplog.set_level(logging.DEBUG)
    redactor.redact("john.doe@example.com")
    assert "john" not in caplog.text and "example.com" not in caplog.text
