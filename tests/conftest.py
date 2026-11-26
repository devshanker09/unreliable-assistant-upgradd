"""Shared fixtures. Tests never need a real key, a network or a .env file."""

from __future__ import annotations

import os

# Never export telemetry from tests (UA_TELEMETRY_EXPORT=off: the otel_exporter plugin records spans in-process only).
os.environ.setdefault("UA_TELEMETRY_EXPORT", "off")

import logging
from collections.abc import Iterator

import pytest

from api.config import Settings, get_settings
from api.logging import clear_registered_secrets

FAKE_KEY = "sk-or-v1-TESTKEY0123456789abcdef"
_ENV_VARS = [
    "ENV",
    "LOG_LEVEL",
    "LOG_JSON",
    "DATABASE_URL",
    "REDIS_URL",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_TIMEOUT_S",
    "OPENROUTER_MAX_RETRIES",
    "OPENROUTER_BACKOFF_BASE_S",
    "OPENROUTER_BACKOFF_MAX_S",
    "OPENROUTER_REFERER",
    "OPENROUTER_APP_TITLE",
]


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Host environment variables (e.g. a real exported key) must never leak into tests."""
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    clear_registered_secrets()
    yield
    get_settings.cache_clear()
    clear_registered_secrets()
    root = logging.getLogger()
    root.handlers[:] = [h for h in root.handlers if h.get_name() != "ua-structured"]


@pytest.fixture
def make_settings():
    def _make(**overrides) -> Settings:
        return Settings(_env_file=None, **overrides)

    return _make


@pytest.fixture
def configured_settings(make_settings) -> Settings:
    return make_settings(
        openrouter_api_key=FAKE_KEY,
        openrouter_model="test/model-x",
        openrouter_backoff_base_s=0.01,
        openrouter_backoff_max_s=0.05,
        log_json=False,
    )
