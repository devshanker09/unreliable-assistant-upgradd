from __future__ import annotations

import respx
from fastapi.testclient import TestClient

from api.main import create_app
from tests.conftest import FAKE_KEY


def test_healthz_is_always_ok_even_when_unconfigured(make_settings):
    with TestClient(create_app(make_settings(log_json=False))) as client:
        r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_readyz_not_ready_without_openrouter_config(make_settings):
    with TestClient(create_app(make_settings(log_json=False))) as client:
        r = client.get("/readyz")
    body = r.json()
    assert r.status_code == 503 and body["status"] == "not_ready"
    assert (
        body["checks"]["openrouter"] == "not_configured"
        and body["openrouter_key_source"] == "unset"
    )


def test_readyz_not_ready_when_only_key_is_set(make_settings):
    with TestClient(
        create_app(make_settings(openrouter_api_key=FAKE_KEY, log_json=False))
    ) as client:
        assert client.get("/readyz").status_code == 503  # model is also required (no default model)


def test_readyz_ready_and_secret_free(configured_settings):
    with TestClient(create_app(configured_settings)) as client:
        r = client.get("/readyz")
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ready"
    assert body["checks"] == {
        "config": "ok",
        "plugins": "ok",
        "openrouter": "ok",
        "postgres": "not_configured",
        "redis": "not_configured",
    }
    assert body["openrouter_key_source"] == "init"  # settings were built from explicit arguments
    assert FAKE_KEY not in r.text and "test/model-x" not in r.text


def test_health_endpoints_make_no_outbound_calls(configured_settings):
    with respx.mock(assert_all_called=False) as router:
        with TestClient(create_app(configured_settings)) as client:
            client.get("/healthz")
            client.get("/readyz")
        assert len(router.calls) == 0


def test_openapi_hidden_in_prod(make_settings):
    with TestClient(create_app(make_settings(env="prod", log_json=False))) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
    with TestClient(create_app(make_settings(log_json=False))) as client:
        assert client.get("/openapi.json").status_code == 200


def test_readiness_is_not_ready_when_plugin_config_is_missing(configured_settings, tmp_path):
    """Fail-closed: if the guardrail plugins cannot be loaded the service must not report ready."""
    settings = configured_settings.model_copy(update={"mcp_config_path": tmp_path / "absent.json"})
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200  # liveness is independent
        r = client.get("/readyz")
    assert r.status_code == 503 and r.json()["checks"]["plugins"] == "fail"
    assert r.json()["checks"]["openrouter"] == "ok"
    assert app.state.plugins is None and app.state.plugins_error == "FileNotFoundError"


def test_readiness_is_not_ready_when_plugin_config_is_invalid(configured_settings, tmp_path):
    bad = tmp_path / "mcp_config.json"
    bad.write_text('{"mcpServers": {}, "plugins": [{"name": "pii_redactor", "stage": "NOPE"}]}')
    app = create_app(configured_settings.model_copy(update={"mcp_config_path": bad}))
    with TestClient(app) as client:
        assert client.get("/readyz").json()["checks"]["plugins"] == "fail"
    assert app.state.plugins_error == "ValidationError"


def test_readiness_is_not_ready_when_a_fail_closed_plugin_is_not_active(configured_settings):
    app = create_app(configured_settings)
    app.state.plugins.disable("pii_redactor", force=True)
    with TestClient(app) as client:
        r = client.get("/readyz")
    assert r.status_code == 503 and r.json()["checks"]["plugins"] == "fail"


def test_readiness_is_not_ready_when_the_config_weakens_a_mandatory_guardrail(
    configured_settings, tmp_path
):
    """FR-02 end to end: dropping the injection shield from mcp_config.json must not go unnoticed."""
    import json
    from pathlib import Path

    cfg = json.loads((Path(__file__).resolve().parents[2] / "mcp_config.json").read_text())
    cfg["plugins"] = [p for p in cfg["plugins"] if p["name"] != "injection_shield"]
    weakened = tmp_path / "mcp_config.json"
    weakened.write_text(json.dumps(cfg))
    app = create_app(configured_settings.model_copy(update={"mcp_config_path": weakened}))
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        r = client.get("/readyz")
    assert r.status_code == 503 and r.json()["checks"]["plugins"] == "fail"
    assert app.state.plugins is None and app.state.plugins_error == "GuardrailPolicyError"
