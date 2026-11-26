"""Application settings (Pydantic Settings).

Precedence, highest first, as fixed by the locked design (ADR-007): explicit constructor
arguments, real process environment variables, the git-ignored ``.env`` file, defaults. A real
environment variable therefore overrides ``.env`` (standard Pydantic Settings behaviour; suits
containers). Blank values and the placeholder text from ``.env.example`` are treated as *absent*
so they fall through to the next source instead of shadowing a real value. Because a stale
exported variable can silently shadow ``.env`` (design A-41), ``precedence_conflicts`` lets the app
warn about it at startup (names only, never values). Secrets are ``SecretStr`` and are never
logged or serialized. No API key or model id is hardcoded.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

OPENROUTER_DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
KeySource = Literal["init", "env", "dotenv", "unset"]
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
# Values shipped in .env.example. Copying that file unedited must not count as "configured".
_PLACEHOLDERS = frozenset({"your_openrouter_api_key", "your_selected_model_id"})


def _is_absent(value: Any) -> bool:
    return isinstance(value, str) and (not value.strip() or value.strip() in _PLACEHOLDERS)


class _OriginTagged(PydanticBaseSettingsSource):
    """Wraps a settings source: drops absent values and records where the API key came from."""

    def __init__(
        self, settings_cls: type[BaseSettings], inner: PydanticBaseSettingsSource, label: KeySource
    ) -> None:
        super().__init__(settings_cls)
        self._inner = inner
        self._label = label

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # unused: __call__ delegates to the wrapped source

    def __call__(self) -> dict[str, Any]:
        data = {k: v for k, v in self._inner().items() if not _is_absent(v)}
        if "openrouter_api_key" in data:
            data["openrouter_key_origin"] = self._label
        return data


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    # --- service ---
    env: Literal["dev", "test", "staging", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_json: bool = True

    # --- OpenRouter (primary external LLM provider, ADR-007). No defaults for key or model. ---
    openrouter_api_key: SecretStr | None = None
    openrouter_model: str | None = None
    openrouter_base_url: str = OPENROUTER_DEFAULT_BASE_URL
    openrouter_timeout_s: float = Field(default=30.0, gt=0, le=300)
    openrouter_max_retries: int = Field(default=2, ge=0, le=5)
    openrouter_backoff_base_s: float = Field(default=0.5, ge=0, le=30)
    openrouter_backoff_max_s: float = Field(default=8.0, ge=0, le=120)
    openrouter_referer: str | None = None
    openrouter_app_title: str | None = "The Unreliable Assistant"

    # Where the key came from (a label, never the value). Set by _OriginTagged; not user input.
    openrouter_key_origin: KeySource | None = Field(default=None, exclude=True, repr=False)

    # --- retrieval (Milestone 4, design.md §5) ---
    vector_index_type: Literal["hnsw", "ivfpq"] = "hnsw"  # ivfpq is a stub that fails loudly
    indexes_dir: Path = _PROJECT_ROOT / "indexes"
    models_dir: Path = _PROJECT_ROOT / "models"
    shard_cache_max: int = Field(default=8, ge=1, le=256)  # LRU cap on loaded tenant shards
    rag_pool_size: int = Field(default=64, ge=1, le=512)  # bulkhead rag_pool=64 (NFR-07)
    onnx_precision: Literal["fp16", "fp32"] = "fp16"  # ADR-002 default; measured, see README
    # Server-side deadline for one hybrid_retrieve. The design value is 150 ms (config target).
    # A development-only override is allowed and is reported in every benchmark artifact.
    rag_timeout_ms: int = Field(default=150, ge=1, le=60_000)
    rag_debug_tool: bool = False  # hybrid_retrieve_debug: dev only, refused when ENV=prod

    # --- plugin registry (design.md §11): path of mcp_config.json, relative to the project root ---
    mcp_config_path: Path = _PROJECT_ROOT / "mcp_config.json"
    # Connect the MCP servers and build the agent at startup (needs the Compose stack and models).
    agent_enabled: bool = False

    # --- state store (Milestone 3). URLs carry credentials: SecretStr, never logged. ---
    # database_url: least-privilege application role (subject to row-level security).
    # database_admin_url: schema owner, used only by migrations. PostgreSQL only (ADR-014);
    # SQLite only when ENV=test.
    database_url: SecretStr | None = None
    database_admin_url: SecretStr | None = None
    redis_url: SecretStr | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            _OriginTagged(settings_cls, init_settings, "init"),
            _OriginTagged(
                settings_cls, env_settings, "env"
            ),  # real environment beats .env (ADR-007)
            _OriginTagged(settings_cls, dotenv_settings, "dotenv"),
            file_secret_settings,
        )

    @field_validator("openrouter_api_key", "openrouter_model", "openrouter_referer", mode="before")
    @classmethod
    def _absent_is_none(cls, v: Any) -> Any:
        return None if _is_absent(v) else v

    @field_validator("openrouter_base_url")
    @classmethod
    def _base_url_shape(cls, v: str) -> str:
        parts = urlsplit(v.strip())
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("OPENROUTER_BASE_URL must be an http(s) URL")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError("OPENROUTER_BASE_URL must not contain credentials, query or fragment")
        return v.strip().rstrip("/")

    @model_validator(mode="after")
    def _cross_checks(self) -> Settings:
        if self.env in {"staging", "prod"} and not self.openrouter_base_url.startswith("https://"):
            raise ValueError("OPENROUTER_BASE_URL must use https outside dev/test")
        if self.rag_debug_tool and self.env == "prod":
            raise ValueError("RAG_DEBUG_TOOL must not be enabled when ENV=prod")
        for url in (self.database_url, self.database_admin_url):
            if url and urlsplit(url.get_secret_value()).scheme.lower().startswith("sqlite"):
                if self.env != "test":
                    raise ValueError("SQLite is only allowed when ENV=test (design.md ADR-014)")
        return self

    # --- derived, secret-safe helpers ---
    @property
    def openrouter_configured(self) -> bool:
        return self.openrouter_api_key is not None and self.openrouter_model is not None

    @property
    def openrouter_key_source(self) -> KeySource:
        """Where the key came from, as a label only (never the value)."""
        if self.openrouter_api_key is None:
            return "unset"
        return self.openrouter_key_origin or "init"

    @property
    def docs_enabled(self) -> bool:
        return self.env != "prod"

    def safe_summary(self) -> dict[str, Any]:
        """Configuration summary that is safe to log: no secrets, no credentials in URLs."""
        return {
            "env": self.env,
            "log_level": self.log_level,
            "log_json": self.log_json,
            "openrouter_configured": self.openrouter_configured,
            "openrouter_key_source": self.openrouter_key_source,
            "openrouter_model": self.openrouter_model,
            "openrouter_base_url": self.openrouter_base_url,
            "openrouter_timeout_s": self.openrouter_timeout_s,
            "openrouter_max_retries": self.openrouter_max_retries,
            "database_configured": self.database_url is not None,
            "redis_configured": self.redis_url is not None,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()


def precedence_conflicts(env_file: str | Path = ".env") -> list[str]:
    """Names of settings defined both in the environment and in ``.env`` with *different* values.

    In that case the environment value is used (ADR-007) and the ``.env`` value is silently
    ignored, which is the confusing case in design A-41. Values are compared, never returned.
    """
    env = {k: v for k, v in EnvSettingsSource(Settings)().items() if not _is_absent(v)}
    dotenv = {
        k: v
        for k, v in DotEnvSettingsSource(Settings, env_file=env_file)().items()
        if not _is_absent(v)
    }
    return sorted(k.upper() for k in env.keys() & dotenv.keys() if env[k] != dotenv[k])


def dotenv_is_insecure(env_file: str | Path = ".env") -> bool:
    """True if ``.env`` exists and is readable or writable by group/other (secrets live there)."""
    try:
        return bool(Path(env_file).stat().st_mode & 0o077)
    except OSError:
        return False  # missing file: nothing to protect
