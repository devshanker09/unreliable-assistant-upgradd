"""Shared helpers: paths, tenant list, secret-safe settings flags, opt-in connectivity probes."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
CORPUS_DIR = ROOT / "corpus"
VAULT_DIR = ROOT / "knowledge_vault"
RESULTS_DIR = ROOT / "docs" / "results"
MCP_CONFIG = ROOT / "mcp_config.json"
WORKFLOW_PNG = ROOT / "docs" / "workflow_orchestration.png"


def list_tenants(corpus_dir: Path = CORPUS_DIR) -> list[str]:
    """Tenant ids = sub-directory names of corpus/ that hold markdown documents."""
    if not corpus_dir.is_dir():
        return []
    return sorted(d.name for d in corpus_dir.iterdir() if d.is_dir() and any(d.glob("*.md")))


def settings_flags() -> dict[str, bool | str]:
    """Booleans only. Secret values are never read into the UI (design section 22)."""
    try:
        from api.config import get_settings

        s = get_settings()
        return {
            "openrouter_configured": s.openrouter_api_key is not None,
            "database_configured": s.database_url is not None,
            "redis_configured": s.redis_url is not None,
        }
    except Exception as exc:  # misconfiguration must not break the workbench
        return {"error": type(exc).__name__}


def _secret(name: str) -> str | None:
    from api.config import get_settings

    v = getattr(get_settings(), name)
    return v.get_secret_value() if v is not None else None


def probe_postgres(timeout_s: int = 2) -> tuple[bool, str]:
    """Explicit user action only (never at import). Returns (connected, reason-without-secrets)."""
    try:
        url = _secret("database_url")
        if not url:
            return False, "not configured (DATABASE_URL unset)"
        from sqlalchemy import create_engine, text

        engine = create_engine(url, connect_args={"connect_timeout": timeout_s})
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        finally:
            engine.dispose()
        return True, "reachable"
    except Exception as exc:
        return False, f"not connected ({type(exc).__name__})"


def probe_redis(timeout_s: int = 2) -> tuple[bool, str]:
    try:
        url = _secret("redis_url")
        if not url:
            return False, "not configured (REDIS_URL unset)"
        import redis

        client = redis.Redis.from_url(
            url, socket_connect_timeout=timeout_s, socket_timeout=timeout_s
        )
        client.ping()
        return True, "reachable"
    except Exception as exc:
        return False, f"not connected ({type(exc).__name__})"


def safe_url(url: str | None) -> str | None:
    """scheme://host:port/path with any credentials removed."""
    if not url:
        return None
    p = urlsplit(url)
    host = p.hostname or ""
    port = f":{p.port}" if p.port else ""
    return f"{p.scheme}://{host}{port}{p.path}"
