"""Liveness and readiness endpoints (design.md FR-18; paths are `[R]`).

These run outside any future RAG bulkhead and never call OpenRouter, so a provider outage cannot
fail liveness. Readiness reports configuration state only; it does not claim the provider is up.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from api import __version__
from api.config import Settings

router = APIRouter(tags=["health"])

CheckState = Literal["ok", "not_configured", "fail"]


class LivenessResponse(BaseModel):
    status: Literal["ok"] = "ok"
    version: str = __version__


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    version: str = __version__
    env: str
    checks: dict[str, CheckState]
    openrouter_key_source: Literal["init", "env", "dotenv", "unset"]


@router.get("/healthz", response_model=LivenessResponse)
async def healthz() -> LivenessResponse:
    return LivenessResponse()


def compute_readiness(settings: Settings, plugins_ok: bool = False) -> ReadinessResponse:
    checks: dict[str, CheckState] = {
        "config": "ok",
        # Every fail-closed guardrail plugin (PII redactor, injection shield) must be active.
        "plugins": "ok" if plugins_ok else "fail",
        "openrouter": "ok" if settings.openrouter_configured else "not_configured",
        # Not required until their milestones; reported honestly rather than faked.
        "postgres": "not_configured",
        "redis": "not_configured",
    }
    required = ("config", "plugins", "openrouter")
    ready = all(checks[name] == "ok" for name in required)
    return ReadinessResponse(
        status="ready" if ready else "not_ready",
        env=settings.env,
        checks=checks,
        openrouter_key_source=settings.openrouter_key_source,
    )


@router.get("/readyz", response_model=ReadinessResponse)
async def readyz(request: Request) -> JSONResponse:
    registry = request.app.state.plugins
    report = compute_readiness(
        request.app.state.settings, plugins_ok=bool(registry and registry.healthy)
    )
    return JSONResponse(
        status_code=200 if report.status == "ready" else 503,
        content=report.model_dump(mode="json"),
    )
