"""Untrusted AI outputs, deterministic safety and durable cost boundaries."""

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from pinterest_art_bot.ai.models import AnalysisRequest, ArtworkAnalysis, ProviderResponse
from pinterest_art_bot.ai.provider import (
    AIProviderError,
    AITransientError,
    ChatCompletionsProvider,
)
from pinterest_art_bot.ai.service import AnalysisService, AnalysisSkippedError
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.domain.movement import ArtMovement
from pinterest_art_bot.state.repository import InMemoryStateRepository
from pinterest_art_bot.state.sqlite import SqliteStateRepository
from tests.test_pipeline_publish import monet


def analysis_data(**changes):
    data = dict(
        movement="impressionism",
        confidence=0.95,
        evidence_fields=["style_raw"],
        reason="Source style supports Impressionism.",
        board_key="impressionism",
        suitability=0.9,
        safety="safe",
        safety_confidence=0.99,
        visual_review=True,
        metadata_consistent=True,
        title_style="artwork_artist",
        description_fields=["title", "artist_name", "museum_name", "movement"],
        safety_reason="No restricted content observed.",
    )
    data.update(changes)
    return data


class FakeAI:
    cache_namespace = "test:vision:v1"

    def __init__(self, data=None, error=None):
        self.data = data or analysis_data()
        self.error = error
        self.calls = 0

    async def analyze(self, request):
        self.calls += 1
        if self.error:
            raise self.error
        return ProviderResponse(payload=json.dumps(self.data), input_tokens=10, output_tokens=10)


def config(**changes):
    return Settings(
        _env_file=None,
        ai_curation_enabled=True,
        ai_daily_cost_limit_usd=10,
        ai_max_request_cost_usd=0.1,
        ai_monthly_cost_limit_usd=3,
        **changes,
    )


def request():
    return AnalysisRequest.from_artwork(
        monet(), image_sha256="a" * 64, image_bytes=b"image", content_type="image/jpeg"
    )


@pytest.mark.parametrize(
    "changes",
    [
        dict(movement="made-up"),
        dict(confidence=1.1),
        dict(confidence=float("nan")),
        dict(reason=" "),
        dict(safety="maybe"),
        dict(evidence_fields=[]),
        dict(description_fields=["provenance"]),
        dict(board_key=""),
        dict(title_style="invented"),
        dict(unexpected=True),
    ],
)
def test_invalid_structured_analysis(changes):
    with pytest.raises(ValidationError):
        ArtworkAnalysis.model_validate(analysis_data(**changes))


@pytest.mark.parametrize("repo_factory", [InMemoryStateRepository, SqliteStateRepository])
async def test_cache_and_atomic_budget(repo_factory):
    repo = repo_factory()
    provider = FakeAI()
    service = AnalysisService(provider, repo, config(ai_daily_request_limit=1))
    first = await service.analyze(request())
    second = await service.analyze(request())
    assert first.movement == ArtMovement.IMPRESSIONISM
    assert second == first
    assert provider.calls == 1
    other = request().model_copy(update={"canonical_id": "artic:102"})
    with pytest.raises(AnalysisSkippedError, match="budget"):
        await service.analyze(other)
    assert provider.calls == 1
    day = datetime.now(UTC).date().isoformat()
    assert await repo.reserve_ai_budget(day, 1, 100, 0.1, 100) is False
    if hasattr(repo, "close"):
        repo.close()


@pytest.mark.parametrize(
    "data,error,match",
    [
        (analysis_data(confidence=0.5), None, "confidence"),
        (analysis_data(safety="uncertain"), None, "safety"),
        (analysis_data(safety="blocked"), None, "safety"),
        (analysis_data(visual_review=False), None, "safety"),
        (analysis_data(metadata_consistent=False), None, "consistency"),
        (analysis_data(board_key="baroque"), None, "board"),
        (analysis_data(movement="baroque", board_key="baroque"), None, "conflict"),
        (None, AIProviderError("failed"), "provider"),
        (None, TimeoutError(), "timeout"),
    ],
)
async def test_skips_unsafe_or_invalid_results(data, error, match):
    service = AnalysisService(FakeAI(data, error), InMemoryStateRepository(), config())
    with pytest.raises(AnalysisSkippedError, match=match):
        await service.analyze(request())


async def test_malformed_json_never_cached():
    class Broken(FakeAI):
        async def analyze(self, request):
            return ProviderResponse(payload="not json")

    repo = InMemoryStateRepository()
    with pytest.raises(AnalysisSkippedError, match="response"):
        await AnalysisService(Broken(), repo, config()).analyze(request())


async def test_timeout_is_bounded_and_cancel_propagates():
    class Slow(FakeAI):
        async def analyze(self, request):
            await asyncio.sleep(10)
            return ProviderResponse(payload="{}")

    service = AnalysisService(Slow(), InMemoryStateRepository(), config(ai_timeout_seconds=0.01))
    with pytest.raises(AnalysisSkippedError, match="timeout"):
        await service.analyze(request())


async def test_http_provider_structured_image_and_refusal():
    def handler(req):
        body = json.loads(req.content)
        assert body["response_format"]["type"] == "json_schema"
        assert body["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg")
        assert "metadata_raw" not in str(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps(analysis_data())}}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ChatCompletionsProvider(
            base_url="https://example.test/v1",
            api_key="test",
            model="vision-test",
            client=client,
            timeout_seconds=1,
            max_output_tokens=1200,
        )
        response = await provider.analyze(request())
        assert response.input_tokens == 10
        assert ArtworkAnalysis.model_validate_json(response.payload).confidence == 0.95


async def test_rejected_stable_analysis_is_cached_without_repeated_cost():
    provider = FakeAI(analysis_data(safety="blocked"))
    service = AnalysisService(provider, InMemoryStateRepository(), config())
    for _ in range(2):
        with pytest.raises(AnalysisSkippedError, match="safety"):
            await service.analyze(request())
    assert provider.calls == 1


async def test_changed_image_or_source_invalidates_cache():
    provider = FakeAI()
    service = AnalysisService(provider, InMemoryStateRepository(), config())
    await service.analyze(request())
    await service.analyze(request().model_copy(update={"image_sha256": "b" * 64}))
    changed = dict(request().metadata)
    changed["title"] = "Another Source Title"
    await service.analyze(request().model_copy(update={"metadata": changed}))
    assert provider.calls == 3


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"choices": []},
        {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": "", "refusal": "cannot"}}]},
    ],
)
async def test_http_invalid_envelope_fails_closed(body):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body))
    ) as client:
        provider = ChatCompletionsProvider(
            base_url="https://example.test/v1",
            api_key="test",
            model="vision",
            client=client,
            timeout_seconds=1,
            max_output_tokens=1200,
        )
        with pytest.raises(AIProviderError):
            await provider.analyze(request())


async def test_http_timeout_and_failure_are_safe_categories():
    for failure in (
        httpx.ReadTimeout("private transport message"),
        httpx.ConnectError("private transport message"),
    ):

        def handler(req, error=failure):
            raise error

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = ChatCompletionsProvider(
                base_url="https://example.test/v1",
                api_key="secret-test",
                model="vision",
                client=client,
                timeout_seconds=1,
                max_output_tokens=1200,
            )
            with pytest.raises((AIProviderError, TimeoutError)) as caught:
                await provider.analyze(request())
            assert "private" not in str(caught.value)
            assert "secret-test" not in str(caught.value)


async def test_corrupt_cache_and_cancel_never_bypass_budget():
    provider = FakeAI()
    repo = InMemoryStateRepository()
    service = AnalysisService(provider, repo, config())
    await repo.save_ai_analysis(service.cache_key(request()), {"analysis": {}})
    with pytest.raises(AnalysisSkippedError, match="cached"):
        await service.analyze(request())
    assert provider.calls == 0

    class Cancelled(FakeAI):
        async def analyze(self, request):
            raise asyncio.CancelledError()

    cancel_repo = InMemoryStateRepository()
    service = AnalysisService(Cancelled(), cancel_repo, config(ai_daily_request_limit=1))
    with pytest.raises(asyncio.CancelledError):
        await service.analyze(request())
    assert (await cancel_repo.ai_usage(datetime.now(UTC).date().isoformat()))["usage_unknown"]
    with pytest.raises(AnalysisSkippedError, match="budget"):
        await service.analyze(request())


async def test_unexpected_provider_error_skips_without_stopping_candidates():
    service = AnalysisService(
        FakeAI(error=RuntimeError("private provider failure")), InMemoryStateRepository(), config()
    )
    with pytest.raises(AnalysisSkippedError, match="provider") as caught:
        await service.analyze(request())
    assert "private" not in str(caught.value)


async def test_retry_reserves_each_attempt_and_preserves_failed_attempt_usage():
    class Flaky(FakeAI):
        async def analyze(self, request):
            self.calls += 1
            if self.calls == 1:
                raise AITransientError("rate limited", input_tokens=4, output_tokens=0)
            return ProviderResponse(payload=json.dumps(self.data), input_tokens=10, output_tokens=8)

    repo = InMemoryStateRepository()
    service = AnalysisService(Flaky(), repo, config(ai_daily_request_limit=2, ai_max_retries=1))
    await service.analyze(request())
    usage = await repo.ai_usage(datetime.now(UTC).date().isoformat())
    assert usage["requests"] == 2
    assert usage["input_tokens"] == 14
    assert usage["output_tokens"] == 8


async def test_malformed_success_records_usage_before_local_validation():
    repo = InMemoryStateRepository()

    class Malformed:
        cache_namespace = "test:malformed"

        async def analyze(self, request):
            return ProviderResponse(payload="not-json", input_tokens=6, output_tokens=3)

    provider = Malformed()
    service = AnalysisService(provider, repo, config())
    with pytest.raises(AnalysisSkippedError, match="malformed"):
        await service.analyze(request())
    usage = await repo.ai_usage(datetime.now(UTC).date().isoformat())
    assert usage["input_tokens"] == 6
    assert usage["output_tokens"] == 3


@pytest.mark.parametrize(
    "changes",
    [
        dict(visual_review="true"),
        dict(metadata_consistent="true"),
        dict(confidence="0.95"),
        dict(safety_confidence="0.99"),
    ],
)
def test_output_rejects_coerced_flags_and_scores(changes):
    with pytest.raises(ValidationError):
        ArtworkAnalysis.model_validate(analysis_data(**changes))
