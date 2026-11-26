from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import __version__
from api.llm.openrouter import OpenRouterClient
from api.main import create_app


def test_factory_returns_app_with_expected_routes(make_settings):
    app = create_app(make_settings(log_json=False))
    assert isinstance(app, FastAPI) and app.version == __version__
    paths = set(app.openapi()["paths"])
    assert {"/healthz", "/readyz"} <= paths
    # Milestone 7 adds exactly one public endpoint (design §6.8).
    assert {p for p in paths if p.startswith("/api/v1")} == {"/api/v1/agent/query"}


def test_lifespan_creates_and_closes_llm_client_only_when_configured(
    make_settings, configured_settings
):
    unconfigured = create_app(make_settings(log_json=False))
    with TestClient(unconfigured):
        assert unconfigured.state.llm is None

    configured = create_app(configured_settings)
    with TestClient(configured):
        client = configured.state.llm
        assert isinstance(client, OpenRouterClient) and not client._http.is_closed
    assert client._http.is_closed


def test_apps_are_independent(make_settings, configured_settings):
    a = create_app(make_settings(log_json=False))
    b = create_app(configured_settings)
    assert a.state.settings is not b.state.settings


def test_startup_warns_about_precedence_conflict_and_insecure_dotenv(tmp_path, monkeypatch, caplog):
    """Production path (no explicit settings): names only, never values."""
    import logging

    from api.config import get_settings

    env_file = tmp_path / ".env"
    env_file.write_text("OPENROUTER_API_KEY=sk-or-dotenv-value-1111\nOPENROUTER_MODEL=m\n")
    env_file.chmod(0o644)
    monkeypatch.chdir(tmp_path)  # Settings() and the hygiene checks read ./.env
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env-value-2222")
    get_settings.cache_clear()
    caplog.set_level(logging.WARNING)
    with TestClient(create_app()):
        pass
    records = {r.getMessage(): r for r in caplog.records}
    assert records["env_overrides_dotenv"].names == "OPENROUTER_API_KEY"
    assert "dotenv_permissions" in records
    everything = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert "dotenv-value-1111" not in everything and "env-value-2222" not in everything


def test_plugin_registry_is_loaded_from_the_blueprint_config(configured_settings):
    app = create_app(configured_settings)
    registry = app.state.plugins
    assert registry is not None and registry.healthy and app.state.plugins_error is None
    assert registry.describe()["pii_redactor"] == "active"
    assert registry.describe()["injection_shield"] == "active"


def test_no_public_endpoint_exposes_the_guardrails_yet(configured_settings):
    """The guardrails are reachable only through the one agent endpoint (Milestone 7)."""
    paths = set(create_app(configured_settings).openapi()["paths"])
    assert paths == {"/healthz", "/readyz", "/api/v1/agent/query"}
