"""HTTP contract tests for the configured vision provider (no live API calls)."""

import json

import httpx
import pytest

from pinterest_art_bot.ai.provider import AIProviderError, AITransientError, ChatCompletionsProvider
from tests.test_ai_analysis import analysis_data, request


async def test_provider_sends_supported_schema_and_extracts_usage():
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        schema = body["response_format"]["json_schema"]["schema"]
        serialized_schema = json.dumps(schema)
        assert body["model"] == "configured-model"
        for keyword in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems"):
            assert f'"{keyword}"' not in serialized_schema
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps(analysis_data())}}
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 34},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ChatCompletionsProvider(
            base_url="https://api.example.test/v1",
            api_key="test-only",
            model="configured-model",
            timeout_seconds=1,
            max_output_tokens=1200,
            client=client,
        )
        response = await provider.analyze(request())
    assert response.input_tokens == 12
    assert response.output_tokens == 34


@pytest.mark.parametrize("finish_reason,refusal", [("stop", "no"), ("length", None)])
async def test_provider_error_retains_usage_without_exposing_body(finish_reason, refusal):
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": finish_reason,
                        "message": {"content": "private output", "refusal": refusal},
                    }
                ],
                "usage": {"prompt_tokens": 7, "completion_tokens": 2},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ChatCompletionsProvider(
            base_url="https://api.example.test/v1",
            api_key="test-only",
            model="configured-model",
            timeout_seconds=1,
            max_output_tokens=1200,
            client=client,
        )
        with pytest.raises(AIProviderError) as caught:
            await provider.analyze(request())
    assert caught.value.input_tokens == 7
    assert caught.value.output_tokens == 2
    assert "private output" not in str(caught.value)


async def test_rate_limit_is_classified_as_retryable():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(429, json={"error": {}}))
    ) as client:
        provider = ChatCompletionsProvider(
            base_url="https://api.example.test/v1",
            api_key="test-only",
            model="configured-model",
            timeout_seconds=1,
            max_output_tokens=1200,
            client=client,
        )
        with pytest.raises(AITransientError):
            await provider.analyze(request())


async def test_retry_after_header_is_exposed_as_a_bounded_retry_hint():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(429, headers={"Retry-After": "12"}, json={"error": {}})
        )
    ) as client:
        provider = ChatCompletionsProvider(
            base_url="https://api.example.test/v1",
            api_key="test-only",
            model="configured-model",
            timeout_seconds=1,
            max_output_tokens=1200,
            client=client,
        )
        with pytest.raises(AITransientError) as caught:
            await provider.analyze(request())
    assert caught.value.retry_after_seconds == 12
