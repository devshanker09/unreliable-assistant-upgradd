from __future__ import annotations

import pytest
from pydantic import ValidationError

from api.config import (
    OPENROUTER_DEFAULT_BASE_URL,
    Settings,
    dotenv_is_insecure,
    get_settings,
    precedence_conflicts,
)
from tests.conftest import FAKE_KEY


def test_defaults_have_no_key_or_model(make_settings):
    s = make_settings()
    assert s.openrouter_api_key is None and s.openrouter_model is None  # never hardcoded
    assert s.openrouter_base_url == OPENROUTER_DEFAULT_BASE_URL == "https://openrouter.ai/api/v1"
    assert not s.openrouter_configured and s.openrouter_key_source == "unset"
    assert s.env == "dev" and s.docs_enabled


def test_key_is_secret_everywhere(make_settings):
    s = make_settings(openrouter_api_key=FAKE_KEY, openrouter_model="m")
    assert FAKE_KEY not in repr(s) and FAKE_KEY not in str(s)
    assert FAKE_KEY not in s.model_dump_json()
    assert FAKE_KEY not in str(s.safe_summary())
    assert s.openrouter_api_key.get_secret_value() == FAKE_KEY


def test_loads_from_environment(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPENROUTER_MODEL", "vendor/some-model")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://example.test/api/v1/")
    monkeypatch.setenv("OPENROUTER_TIMEOUT_S", "12.5")
    monkeypatch.setenv("OPENROUTER_MAX_RETRIES", "3")
    s = Settings(_env_file=None)
    assert s.openrouter_configured and s.openrouter_key_source == "env"
    assert s.openrouter_model == "vendor/some-model"
    assert s.openrouter_base_url == "https://example.test/api/v1"  # trailing slash stripped
    assert s.openrouter_timeout_s == 12.5 and s.openrouter_max_retries == 3


def test_loads_from_dotenv_file_and_labels_source(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"OPENROUTER_API_KEY={FAKE_KEY}\nOPENROUTER_MODEL=from/dotenv\nLOG_LEVEL=DEBUG\n"
    )
    s = Settings(_env_file=env_file)
    assert s.openrouter_model == "from/dotenv" and s.log_level == "DEBUG"
    assert s.openrouter_key_source == "dotenv"


def test_real_environment_overrides_dotenv_per_locked_design(tmp_path, monkeypatch):
    """ADR-007: real environment variables take precedence over .env."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENROUTER_API_KEY=sk-or-from-dotenv-0000\nOPENROUTER_MODEL=dotenv/model\n"
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPENROUTER_MODEL", "env/model")
    s = Settings(_env_file=env_file)
    assert s.openrouter_model == "env/model"
    assert s.openrouter_api_key.get_secret_value() == FAKE_KEY
    assert s.openrouter_key_source == "env"


def test_dotenv_is_used_when_environment_does_not_define_the_value(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(f"OPENROUTER_API_KEY={FAKE_KEY}\n")
    monkeypatch.setenv("OPENROUTER_MODEL", "env/model")  # model from env, key only in .env
    s = Settings(_env_file=env_file)
    assert (
        s.openrouter_api_key.get_secret_value() == FAKE_KEY and s.openrouter_key_source == "dotenv"
    )
    assert s.openrouter_model == "env/model" and s.openrouter_configured


def test_blank_exported_variable_does_not_shadow_dotenv(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(f"OPENROUTER_API_KEY={FAKE_KEY}\nOPENROUTER_MODEL=dotenv/model\n")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")  # e.g. `export OPENROUTER_API_KEY=`
    monkeypatch.setenv("OPENROUTER_MODEL", "   ")
    s = Settings(_env_file=env_file)
    assert (
        s.openrouter_api_key.get_secret_value() == FAKE_KEY and s.openrouter_key_source == "dotenv"
    )
    assert s.openrouter_model == "dotenv/model"


@pytest.mark.parametrize(
    "dotenv_line",
    [
        "OPENROUTER_API_KEY=",
        "OPENROUTER_API_KEY=   ",
        "OPENROUTER_API_KEY=your_openrouter_api_key",  # .env.example copied unedited
    ],
)
def test_blank_or_placeholder_dotenv_value_does_not_shadow_environment(
    tmp_path, monkeypatch, dotenv_line
):
    env_file = tmp_path / ".env"
    env_file.write_text(dotenv_line + "\nOPENROUTER_MODEL=your_selected_model_id\n")
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPENROUTER_MODEL", "env/model")
    s = Settings(_env_file=env_file)
    assert s.openrouter_api_key.get_secret_value() == FAKE_KEY and s.openrouter_key_source == "env"
    assert s.openrouter_model == "env/model"


def test_unedited_env_example_means_not_configured(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENROUTER_API_KEY=your_openrouter_api_key\nOPENROUTER_MODEL=your_selected_model_id\n"
    )
    s = Settings(_env_file=env_file)
    assert s.openrouter_api_key is None and s.openrouter_model is None
    assert not s.openrouter_configured and s.openrouter_key_source == "unset"


def test_explicit_arguments_beat_everything_and_are_labelled(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("OPENROUTER_API_KEY=sk-or-from-dotenv-0000\n")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-from-env-0000")
    s = Settings(_env_file=env_file, openrouter_api_key=FAKE_KEY)
    assert s.openrouter_api_key.get_secret_value() == FAKE_KEY and s.openrouter_key_source == "init"


def test_key_origin_label_is_not_exposed_as_data(make_settings):
    s = make_settings(openrouter_api_key=FAKE_KEY)
    assert "openrouter_key_origin" not in s.model_dump()
    assert "openrouter_key_origin" not in repr(s)


def test_precedence_conflicts_reports_names_only(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENROUTER_API_KEY=sk-or-dotenv-value-1111\nOPENROUTER_MODEL=same/model\nLOG_LEVEL=DEBUG\n"
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env-value-2222")  # differs -> conflict
    monkeypatch.setenv("OPENROUTER_MODEL", "same/model")  # identical -> no conflict
    result = precedence_conflicts(env_file)
    assert result == ["OPENROUTER_API_KEY"]
    assert "value" not in " ".join(result)  # names only, never values


def test_precedence_conflicts_ignores_blank_and_missing(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("OPENROUTER_API_KEY=sk-or-dotenv-value-1111\n")
    assert precedence_conflicts(env_file) == []  # nothing exported
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    assert precedence_conflicts(env_file) == []  # blank export is "absent"
    assert precedence_conflicts(tmp_path / "missing.env") == []


def test_dotenv_permission_check(tmp_path):
    f = tmp_path / ".env"
    f.write_text("X=1\n")
    f.chmod(0o600)
    assert not dotenv_is_insecure(f)
    f.chmod(0o640)
    assert dotenv_is_insecure(f)
    f.chmod(0o644)
    assert dotenv_is_insecure(f)
    assert not dotenv_is_insecure(tmp_path / "does-not-exist")


def test_blank_values_are_treated_as_unset(make_settings):
    s = make_settings(openrouter_api_key="  ", openrouter_model="")
    assert s.openrouter_api_key is None and s.openrouter_model is None


@pytest.mark.parametrize(
    "bad",
    [
        {"openrouter_base_url": "ftp://x"},
        {"openrouter_base_url": "not a url"},
        {"openrouter_base_url": "https://user:pw@host/api"},
        {"openrouter_base_url": "https://host/api?key=1"},
        {"openrouter_timeout_s": 0},
        {"openrouter_timeout_s": -1},
        {"openrouter_max_retries": -1},
        {"openrouter_max_retries": 6},
        {"log_level": "LOUD"},
        {"env": "qa"},
    ],
)
def test_invalid_values_are_rejected(make_settings, bad):
    with pytest.raises(ValidationError):
        make_settings(**bad)


def test_https_required_outside_dev(make_settings):
    make_settings(env="dev", openrouter_base_url="http://localhost:9999/v1")  # allowed locally
    for env in ("staging", "prod"):
        with pytest.raises(ValidationError):
            make_settings(env=env, openrouter_base_url="http://example.test/v1")


def test_sqlite_only_allowed_in_test_env(make_settings):
    assert make_settings(env="test", database_url="sqlite:///:memory:").database_url
    for env in ("dev", "staging", "prod"):
        with pytest.raises(ValidationError):
            make_settings(env=env, database_url="sqlite:///app.db")
    assert make_settings(database_url="postgresql://u:p@localhost:5432/db").database_url


def test_docs_disabled_in_prod(make_settings):
    assert not make_settings(env="prod").docs_enabled


def test_get_settings_is_cached(monkeypatch):
    monkeypatch.setenv("OPENROUTER_MODEL", "cached/model")
    first = get_settings()
    assert get_settings() is first
