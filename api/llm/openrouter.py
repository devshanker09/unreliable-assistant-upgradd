"""OpenRouter client (OpenAI-compatible ``/chat/completions``).

* Key, model, base URL, timeout and retries come from ``Settings``; nothing is hardcoded.
* Retries (bounded, exponential backoff, ``Retry-After`` honoured) only for timeouts, transport
  errors, HTTP 429 and 5xx. Other 4xx responses fail immediately.
* Prompts, completions and upstream error bodies are never logged. Logged: attempt, status, model,
  duration. OpenRouter latency, rate limits and availability are external (design.md §13.7).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pydantic import SecretStr

from api.config import Settings
from api.errors import ConfigError, UpstreamLLMError
from api.llm.base import ChatRequest, ChatResponse, Usage
from api.logging import register_secret

log = logging.getLogger("api.llm.openrouter")

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_S = 30.0


class OpenRouterClient:
    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.openrouter_timeout_s)
        )
        self._sleep = sleep
        if settings.openrouter_api_key is not None:
            register_secret(settings.openrouter_api_key.get_secret_value())

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    # ------------------------------------------------------------------ public
    async def chat(self, request: ChatRequest) -> ChatResponse:
        s = self._settings
        if s.openrouter_api_key is None:
            raise ConfigError(
                "LLM provider is not configured", detail="OPENROUTER_API_KEY is unset"
            )
        model = request.model or s.openrouter_model
        if not model:
            raise ConfigError("LLM provider is not configured", detail="OPENROUTER_MODEL is unset")

        payload = request.model_dump(exclude_none=True)
        payload["model"] = model
        url = f"{s.openrouter_base_url}/chat/completions"
        headers = self._headers(s.openrouter_api_key)

        attempts = s.openrouter_max_retries + 1
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            retry_after: float | None = None
            try:
                response = await self._http.post(url, json=payload, headers=headers)
            except httpx.TimeoutException:
                outcome = "timeout"
            except httpx.TransportError as exc:
                outcome = f"transport:{type(exc).__name__}"
            else:
                outcome = str(response.status_code)
                if response.status_code == 200:
                    result = self._parse(response, model)
                    self._log(attempt, outcome, model, started)
                    return result
                if response.status_code not in _RETRYABLE_STATUS:
                    self._log(attempt, outcome, model, started)
                    raise UpstreamLLMError(
                        "LLM provider rejected the request", detail=f"status={response.status_code}"
                    )
                retry_after = self._retry_after(response)
            self._log(attempt, outcome, model, started)
            if attempt == attempts:
                raise UpstreamLLMError(
                    "LLM provider request failed",
                    detail=f"exhausted {attempts} attempts, last={outcome}",
                )
            await self._sleep(self._delay(attempt, retry_after))
        raise AssertionError("unreachable")  # pragma: no cover

    # ----------------------------------------------------------------- helpers
    def _headers(self, api_key: SecretStr) -> dict[str, str]:
        s = self._settings
        headers = {
            "Authorization": f"Bearer {api_key.get_secret_value()}",
            "Content-Type": "application/json",
        }
        if s.openrouter_referer:
            headers["HTTP-Referer"] = s.openrouter_referer
        if s.openrouter_app_title:
            headers["X-Title"] = s.openrouter_app_title
        return headers

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        s = self._settings
        backoff = min(
            s.openrouter_backoff_base_s * (2 ** (attempt - 1)), s.openrouter_backoff_max_s
        )
        if retry_after is not None:
            return min(max(retry_after, backoff), _MAX_RETRY_AFTER_S)
        return backoff

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        raw = response.headers.get("retry-after")
        try:
            return float(raw) if raw is not None else None
        except ValueError:
            return None  # HTTP-date form is ignored; normal backoff applies

    @staticmethod
    def _parse(response: httpx.Response, requested_model: str) -> ChatResponse:
        try:
            data: dict[str, Any] = response.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
            if not isinstance(content, str) or not content:
                raise ValueError("empty content")
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            return ChatResponse(
                id=data.get("id") if isinstance(data.get("id"), str) else None,
                model=data.get("model") if isinstance(data.get("model"), str) else requested_model,
                content=content,
                finish_reason=choice.get("finish_reason"),
                usage=Usage(
                    prompt_tokens=usage.get("prompt_tokens"),
                    completion_tokens=usage.get("completion_tokens"),
                    total_tokens=usage.get("total_tokens"),
                ),
            )
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise UpstreamLLMError(
                "LLM provider returned an unusable response",
                detail=f"parse_error={type(exc).__name__}",
            ) from None

    @staticmethod
    def _log(attempt: int, outcome: str, model: str, started: float) -> None:
        log.info(
            "openrouter_call",
            extra={
                "attempt": attempt,
                "outcome": outcome,
                "model": model,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        )
