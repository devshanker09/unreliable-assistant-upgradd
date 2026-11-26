"""FastAPI application factory.

Run:  uvicorn --factory api.main:create_app
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from api import __version__
from api.config import Settings, dotenv_is_insecure, get_settings, precedence_conflicts
from api.errors import register_exception_handlers
from api.llm.openrouter import OpenRouterClient
from api.logging import RequestContextMiddleware, configure_logging
from api.routes import agent as agent_routes
from api.routes import health
from plugins.registry import PluginRegistry

log = logging.getLogger("api.main")


def _load_plugins(settings: Settings) -> tuple[PluginRegistry | None, str | None]:
    """Load the plugin registry; on any failure return (None, error class name), never raise.

    The application still starts so /healthz works, but /readyz reports not ready (fail-closed).
    """
    try:
        registry = PluginRegistry.from_file(settings.mcp_config_path)
    except Exception as exc:
        log.error("plugins_unavailable", extra={"error": type(exc).__name__})
        return None, type(exc).__name__
    return registry, None


def create_app(settings: Settings | None = None) -> FastAPI:
    # Hygiene checks run only for the real application (settings built from the environment),
    # so tests that pass explicit settings never read the developer's real .env.
    production_path = settings is None
    settings = settings or get_settings()
    configure_logging(settings)
    conflicts = precedence_conflicts() if production_path else []
    insecure_dotenv = dotenv_is_insecure() if production_path else False

    registry, plugins_error = _load_plugins(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = OpenRouterClient(settings) if settings.openrouter_configured else None
        app.state.llm = client
        host = None
        if settings.agent_enabled and registry is not None and client is not None:
            try:
                from agent.wiring import start

                app.state.agent, host = await start(settings, registry, client)
            except Exception as exc:  # the API stays up; /api/v1/agent/query reports unavailable
                log.error("agent_start_failed", extra={"error": type(exc).__name__})
        log.info("startup", extra={"config": str(settings.safe_summary())})
        if conflicts:
            log.warning(
                "env_overrides_dotenv",
                extra={
                    "names": ",".join(conflicts),
                    "hint": "the environment value is used and the .env value is ignored; "
                    "unset the exported variable if the .env value is intended",
                },
            )
        if insecure_dotenv:
            log.warning("dotenv_permissions", extra={"hint": "restrict .env: chmod 600 .env"})
        try:
            yield
        finally:
            if host is not None:
                await host.aclose()
            if client is not None:
                await client.aclose()
            log.info("shutdown")

    app = FastAPI(
        title="The Unreliable Assistant",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )
    app.state.settings = settings
    app.state.llm = None
    app.state.plugins = registry  # None when mcp_config.json could not be loaded (fail-closed)
    app.state.plugins_error = plugins_error
    app.state.agent = None  # set by the composition root (agent.wiring) when MCP servers are up
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(agent_routes.router)
    return app
