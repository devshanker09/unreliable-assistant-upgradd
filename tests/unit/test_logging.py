from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient

from api.logging import (
    RedactionFilter,
    configure_logging,
    parse_request_id,
    parse_traceparent,
    redact,
    register_secret,
)
from api.main import create_app
from tests.conftest import FAKE_KEY


@pytest.mark.parametrize(
    "text",
    [
        f"key is {FAKE_KEY} ok",
        "Authorization: Bearer abcdefghijklmnop1234",
        "api_key=supersecretvalue123",
        "token: abcd1234efgh",
        "sk-or-v1-ABCDEFGHIJKLMNOP",
    ],
)
def test_pattern_redaction(text):
    out = redact(text)
    assert "[REDACTED]" in out
    for leaked in (
        "supersecretvalue123",
        "abcdefghijklmnop1234",
        "abcd1234efgh",
        "ABCDEFGHIJKLMNOP",
        FAKE_KEY,
    ):
        assert leaked not in out


def test_registered_secret_is_redacted_even_without_pattern():
    register_secret("plain-secret-without-prefix")
    assert "plain-secret-without-prefix" not in redact("x plain-secret-without-prefix y")


def test_redaction_leaves_ordinary_text_alone():
    assert (
        redact("request completed in 12 ms for tenant_7")
        == "request completed in 12 ms for tenant_7"
    )


def _record(msg, *args, exc_info=None, **extra):
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, msg, args or None, exc_info)
    rec.__dict__.update(extra)
    return rec


def test_filter_redacts_message_args_extras_and_traceback():
    f = RedactionFilter()
    try:
        raise RuntimeError(f"boom {FAKE_KEY}")
    except RuntimeError:
        import sys

        rec = _record(
            "calling with %s", FAKE_KEY, exc_info=sys.exc_info(), header=f"Bearer {FAKE_KEY}"
        )
    f.filter(rec)
    assert FAKE_KEY not in rec.getMessage()
    assert FAKE_KEY not in rec.header
    assert FAKE_KEY not in (rec.exc_text or "") and "RuntimeError" in rec.exc_text
    assert rec.exc_info is None


def test_json_logs_have_context_and_never_contain_key(configured_settings, make_settings, capsys):
    settings = make_settings(
        openrouter_api_key=FAKE_KEY, openrouter_model="m", log_json=True, log_level="INFO"
    )
    app = create_app(settings)
    with TestClient(app) as client:
        client.get(
            "/healthz",
            headers={"x-request-id": "req-abc-123", "Authorization": f"Bearer {FAKE_KEY}"},
        )
        logging.getLogger("test").info("direct log with %s", FAKE_KEY)
    out = capsys.readouterr().out
    assert FAKE_KEY not in out
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    access = next(r for r in lines if r["message"] == "request")
    assert access["request_id"] == "req-abc-123" and access["path"] == "/healthz"
    assert access["status"] == 200 and access["level"] == "INFO" and "timestamp" in access
    assert any(r["message"] == "direct log with [REDACTED]" for r in lines)


def test_text_format_when_json_disabled(make_settings, capsys):
    configure_logging(make_settings(log_json=False))
    logging.getLogger("t").warning("hello")
    assert "WARNING t [None] hello" in capsys.readouterr().out


def test_configure_logging_is_idempotent(make_settings):
    for _ in range(3):
        configure_logging(make_settings())
    ours = [h for h in logging.getLogger().handlers if h.get_name() == "ua-structured"]
    assert len(ours) == 1


def test_request_id_validation():
    assert parse_request_id("abc-123_X.y") == "abc-123_X.y"
    for bad in (None, "", "has space", "x" * 129, "line\nbreak", "semi;colon"):
        generated = parse_request_id(bad)
        assert len(generated) == 32 and generated != bad


def test_traceparent_parsing():
    tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert parse_traceparent(tp) == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert parse_traceparent("garbage") is None and parse_traceparent(None) is None
    assert parse_traceparent("00-" + "g" * 32 + "-00f067aa0ba902b7-01") is None


def test_response_carries_request_id_header(make_settings):
    with TestClient(create_app(make_settings(log_json=False))) as client:
        assert (
            client.get("/healthz", headers={"x-request-id": "mine-1"}).headers["x-request-id"]
            == "mine-1"
        )
        generated = client.get("/healthz", headers={"x-request-id": "bad id!"}).headers[
            "x-request-id"
        ]
        assert generated != "bad id!" and len(generated) == 32


def test_access_log_omits_query_string(make_settings, caplog):
    caplog.set_level(
        logging.INFO
    )  # (the test client's own httpx2 logger is silenced by configure_logging)
    with TestClient(create_app(make_settings(log_json=False))) as client:
        client.get("/healthz?api_key=shouldnotappear")
    ours = [r for r in caplog.records if r.name == "api.access"]
    assert ours and all(
        "?" not in r.path and "shouldnotappear" not in str(r.__dict__) for r in ours
    )
