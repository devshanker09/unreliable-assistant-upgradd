"""Opt-in smoke test against the real OpenRouter API. Skipped unless RUN_LIVE=1.

It spends a few tokens of real credit and needs OPENROUTER_API_KEY and OPENROUTER_MODEL in the
environment or .env. It is NOT part of the default run and proves nothing about latency targets.
"""

from __future__ import annotations

import os

import pytest

from api.config import Settings
from api.llm.base import ChatMessage, ChatRequest
from api.llm.openrouter import OpenRouterClient

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("RUN_LIVE") != "1", reason="set RUN_LIVE=1 to call the real API"
    ),
]


async def test_live_chat_round_trip():
    settings = Settings()  # real environment / .env
    if not settings.openrouter_configured:
        pytest.skip("OPENROUTER_API_KEY / OPENROUTER_MODEL not configured")
    client = OpenRouterClient(settings)
    try:
        result = await client.chat(
            ChatRequest(
                messages=[ChatMessage(role="user", content="Reply with the single word: ok")],
                max_tokens=8,
                temperature=0,
            )
        )
    finally:
        await client.aclose()
    assert result.content.strip()
