"""OpenRouter client tests. All HTTP is mocked with respx: no real API calls, no real key."""

from __future__ import annotations

import json
import logging

import httpx
import pytest
import respx

from api.errors import ConfigError, UpstreamLLMError
from api.llm.base import ChatMessage, ChatRequest
from api.llm.openrouter import OpenRouterClient
from tests.conftest import FAKE_KEY

URL = "https://openrouter.ai/api/v1/chat/completions"
PROMPT = "PROMPT-TEXT-THAT-MUST-NOT-BE-LOGGED"
COMPLETION = "COMPLETION-TEXT-THAT-MUST-NOT-BE-LOGGED"


def ok_body(**over):
    body = {
        "id": "gen-1",
        "model": "vendor/resolved-model",
        "choices": [
            {"message": {"role": "assistant", "content": COMPLETION}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12},
    }
    body.update(over)
    return body


def req(**kw) -> ChatRequest:
    return ChatRequest(messages=[ChatMessage(role="user", content=PROMPT)], **kw)


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(configured_settings, sleeps):
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return OpenRouterClient(configured_settings, sleep=fake_sleep)


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as r:
        yield r


async def test_success_parses_response_and_sends_configured_values(client, router):
    route = router.post(URL).mock(return_value=httpx.Response(200, json=ok_body()))
    result = await client.chat(req(temperature=0.0, max_tokens=50))
    assert result.content == COMPLETION and result.model == "vendor/resolved-model"
    assert result.finish_reason == "stop" and result.usage.total_tokens == 12
    sent = route.calls.last.request
    assert sent.headers["authorization"] == f"Bearer {FAKE_KEY}"
    assert sent.headers["x-title"] == "The Unreliable Assistant"
    payload = json.loads(sent.content)
    assert payload["model"] == "test/model-x"  # from settings, not hardcoded
    assert payload["temperature"] == 0.0 and payload["max_tokens"] == 50
    assert payload["messages"] == [{"role": "user", "content": PROMPT}]


async def test_request_model_overrides_configured_model(client, router):
    route = router.post(URL).mock(return_value=httpx.Response(200, json=ok_body()))
    await client.chat(req(model="other/model"))
    assert json.loads(route.calls.last.request.content)["model"] == "other/model"


async def test_custom_base_url_and_referer_header(make_settings, router):
    settings = make_settings(
        openrouter_api_key=FAKE_KEY,
        openrouter_model="m",
        openrouter_base_url="https://gw.test/v9/",
        openrouter_referer="https://app.test",
        log_json=False,
    )
    route = router.post("https://gw.test/v9/chat/completions").mock(
        return_value=httpx.Response(200, json=ok_body())
    )
    await OpenRouterClient(settings).chat(req())
    assert route.calls.last.request.headers["http-referer"] == "https://app.test"


async def test_429_is_retried_honouring_retry_after(client, router, sleeps):
    route = router.post(URL).mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "2"}),
            httpx.Response(200, json=ok_body()),
        ]
    )
    result = await client.chat(req())
    assert result.content == COMPLETION and route.call_count == 2
    assert sleeps == [2.0]


async def test_5xx_exhausts_bounded_retries(client, router, sleeps, configured_settings):
    route = router.post(URL).mock(return_value=httpx.Response(503, text="upstream down"))
    with pytest.raises(UpstreamLLMError) as err:
        await client.chat(req())
    assert route.call_count == configured_settings.openrouter_max_retries + 1 == 3
    assert len(sleeps) == 2 and sleeps[1] >= sleeps[0]  # exponential, capped by backoff max
    assert err.value.status_code == 502 and "upstream down" not in err.value.message


async def test_backoff_is_capped(client, router, sleeps):
    router.post(URL).mock(return_value=httpx.Response(500))
    with pytest.raises(UpstreamLLMError):
        await client.chat(req())
    assert max(sleeps) <= 0.05


async def test_timeout_is_retried_then_fails(client, router):
    route = router.post(URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(UpstreamLLMError):
        await client.chat(req())
    assert route.call_count == 3


async def test_transport_error_then_success(client, router):
    route = router.post(URL).mock(
        side_effect=[httpx.ConnectError("down"), httpx.Response(200, json=ok_body())]
    )
    assert (await client.chat(req())).content == COMPLETION and route.call_count == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_client_errors_are_not_retried(client, router, status):
    route = router.post(URL).mock(
        return_value=httpx.Response(status, json={"error": {"message": PROMPT}})
    )
    with pytest.raises(UpstreamLLMError) as err:
        await client.chat(req())
    assert (
        route.call_count == 1 and PROMPT not in str(err.value) and PROMPT not in err.value.message
    )


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"choices": []},
        {"choices": [{"message": {}}]},
        {"choices": [{"message": {"content": ""}}]},
        {"choices": [{"message": {"content": 5}}]},
    ],
)
async def test_malformed_success_body_is_an_upstream_error(client, router, body):
    router.post(URL).mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(UpstreamLLMError):
        await client.chat(req())


async def test_non_json_success_body(client, router):
    router.post(URL).mock(return_value=httpx.Response(200, text="<html>not json</html>"))
    with pytest.raises(UpstreamLLMError):
        await client.chat(req())


async def test_missing_key_or_model_makes_no_http_call(make_settings, router):
    for settings in (
        make_settings(openrouter_model="m", log_json=False),
        make_settings(openrouter_api_key=FAKE_KEY, log_json=False),
    ):
        with pytest.raises(ConfigError):
            await OpenRouterClient(settings).chat(req())
    assert len(router.calls) == 0


async def test_logs_never_contain_key_prompt_or_completion(client, router, caplog):
    caplog.set_level(logging.DEBUG)
    router.post(URL).mock(
        side_effect=[httpx.Response(500, text=PROMPT), httpx.Response(200, json=ok_body())]
    )
    await client.chat(req())
    assert "openrouter_call" in caplog.text
    for forbidden in (FAKE_KEY, PROMPT, COMPLETION):
        assert forbidden not in caplog.text
    for record in caplog.records:
        assert FAKE_KEY not in str(record.__dict__)


async def test_failure_messages_do_not_contain_key(client, router):
    router.post(URL).mock(return_value=httpx.Response(401, json={"error": FAKE_KEY}))
    with pytest.raises(UpstreamLLMError) as err:
        await client.chat(req())
    assert FAKE_KEY not in str(err.value) and FAKE_KEY not in repr(err.value)


async def test_aclose_only_closes_owned_client(configured_settings):
    external = httpx.AsyncClient()
    await OpenRouterClient(configured_settings, http_client=external).aclose()
    assert not external.is_closed
    await external.aclose()
    owned = OpenRouterClient(configured_settings)
    await owned.aclose()
    assert owned._http.is_closed


def test_chat_request_contract_is_strict():
    with pytest.raises(ValueError):
        ChatRequest(messages=[])
    with pytest.raises(ValueError):
        ChatMessage(role="tool", content="x")
    with pytest.raises(ValueError):
        ChatMessage(role="user", content="")
    with pytest.raises(ValueError):
        ChatRequest(messages=[ChatMessage(role="user", content="x")], temperature=3)
