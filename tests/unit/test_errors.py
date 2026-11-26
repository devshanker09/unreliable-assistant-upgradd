from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from api.errors import AppError, ConfigError, UpstreamLLMError, ValidationFailed
from api.main import create_app
from contracts.errors import HTTP_STATUS, ErrorCode, ErrorResponse
from tests.conftest import FAKE_KEY


class Body(BaseModel):
    query: str


@pytest.fixture
def app(make_settings) -> FastAPI:
    app = create_app(make_settings(log_json=False))

    @app.get("/_t/app-error")
    async def _app_error():
        raise UpstreamLLMError("LLM provider request failed", detail=f"secret {FAKE_KEY}")

    @app.get("/_t/config-error")
    async def _config_error():
        raise ConfigError()

    @app.get("/_t/validation-error")
    async def _validation_error():
        raise ValidationFailed()

    @app.get("/_t/boom")
    async def _boom():
        raise RuntimeError(f"internal detail with {FAKE_KEY}")

    @app.post("/_t/body")
    async def _body(b: Body):
        return {"ok": True}

    return app


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def test_error_codes_match_locked_design():
    assert {c.value for c in ErrorCode} == {
        "E_SCHEMA",
        "E_RBAC",
        "E_IDEMPOTENT_REPLAY",
        "E_INJECTION",
        "E_PII_FAIL",
        "E_MCP_TIMEOUT",
        "E_BREAKER_OPEN",
        "E_APPROVAL_PENDING",
        "E_ABSTAIN",
        "E_LLM_UPSTREAM",
        "E_INTERNAL",
    }
    assert set(HTTP_STATUS) == set(ErrorCode)
    assert HTTP_STATUS[ErrorCode.E_SCHEMA] == 422 and HTTP_STATUS[ErrorCode.E_LLM_UPSTREAM] == 502
    assert (
        HTTP_STATUS[ErrorCode.E_MCP_TIMEOUT] == 504 and HTTP_STATUS[ErrorCode.E_BREAKER_OPEN] == 503
    )


def test_app_error_is_structured_and_hides_detail(client):
    r = client.get("/_t/app-error", headers={"x-request-id": "rid-1"})
    assert r.status_code == 502
    body = ErrorResponse.model_validate(r.json())
    assert body.code == ErrorCode.E_LLM_UPSTREAM and body.request_id == "rid-1"
    assert r.headers["x-request-id"] == "rid-1"
    assert FAKE_KEY not in r.text and "secret" not in r.text


def test_config_error_is_500_internal(client):
    r = client.get("/_t/config-error")
    assert r.status_code == 500 and r.json()["code"] == "E_INTERNAL"


def test_validation_failed_is_422(client):
    assert client.get("/_t/validation-error").status_code == 422


def test_request_validation_reports_location_not_value(client):
    r = client.post("/_t/body", json={"query": 123, "extra": "SENSITIVE-VALUE-123"})
    assert r.status_code == 422
    assert r.json()["code"] == "E_SCHEMA" and "body.query" in r.json()["message"]
    assert "SENSITIVE-VALUE-123" not in r.text and "123" not in r.json()["message"]


@pytest.mark.parametrize(
    ("method", "path", "status"), [("get", "/nope", 404), ("post", "/healthz", 405)]
)
def test_http_errors_use_the_same_shape(client, method, path, status):
    r = getattr(client, method)(path)
    assert r.status_code == status
    assert r.json()["code"] == "E_SCHEMA" and set(r.json()) == {"code", "message", "request_id"}
    assert r.headers["x-request-id"] == r.json()["request_id"]


def test_unhandled_exception_is_500_without_leaking(client, caplog):
    caplog.set_level(logging.ERROR)
    r = client.get("/_t/boom", headers={"x-request-id": "rid-boom"})
    assert r.status_code == 500
    assert r.json() == {"code": "E_INTERNAL", "message": "Internal error", "request_id": "rid-boom"}
    assert "Traceback" not in r.text and FAKE_KEY not in r.text and "internal detail" not in r.text
    # server-side: logged, but redacted
    assert "unhandled_exception" in caplog.text
    assert FAKE_KEY not in caplog.text


def test_error_response_model_forbids_extra_fields():
    with pytest.raises(ValueError):
        ErrorResponse(code=ErrorCode.E_INTERNAL, message="x", request_id="r", stack="trace")


def test_app_error_defaults():
    assert isinstance(ConfigError(), AppError) and ConfigError().status_code == 500
    assert UpstreamLLMError().status_code == 502 and ValidationFailed().status_code == 422
