"""AI-assisted planning retains deterministic gates and guarded writes."""

from datetime import UTC, datetime

from pinterest_art_bot.ai.service import AnalysisService
from pinterest_art_bot.pipeline.models import DiscoveryRequest, PipelineDecision
from pinterest_art_bot.pipeline.runner import PipelineRunner
from pinterest_art_bot.state.repository import InMemoryStateRepository
from tests.conftest import FakeMuseumProvider
from tests.test_ai_analysis import FakeAI, analysis_data, config
from tests.test_pipeline_publish import image_client, monet


def runner(artworks, data=None, **settings):
    repo = InMemoryStateRepository()
    ai = FakeAI(data)
    cfg = config(**settings)
    service = AnalysisService(ai, repo, cfg)
    result = PipelineRunner(
        providers={"artic": FakeMuseumProvider(artworks)},
        settings=cfg,
        state_repo=repo,
        analysis_service=service,
    )
    return result, ai, repo


async def test_rights_and_metadata_before_ai():
    from pinterest_art_bot.domain.artwork import ArtworkIdentity

    run, ai, repo = runner(
        [
            monet(public_domain=False),
            monet(title=" ", identity=ArtworkIdentity(source="artic", source_object_id="102")),
        ]
    )
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic", limit=2), http_client=http)
    assert ai.calls == 0
    assert {item.decision for item in summary.items} == {
        PipelineDecision.RIGHTS_DENIED,
        PipelineDecision.METADATA_INVALID,
    }
    assert summary.pinterest_writes == 0
    assert (
        await repo.count_records_by_state(
            __import__(
                "pinterest_art_bot.domain.publication", fromlist=["PublicationState"]
            ).PublicationState.PUBLISHED
        )
        == 0
    )


async def test_safety_skip_and_conflict_skip():
    run, ai, _repo = runner([monet()], analysis_data(safety="uncertain"))
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic"), http_client=http)
    assert summary.plans == []
    assert summary.items[0].decision == PipelineDecision.AI_SKIPPED
    run, ai, _repo = runner([monet(year_start=-500, year_end=-400)])
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic"), http_client=http)
    assert ai.calls == 0
    assert summary.plans == []


async def test_ready_uses_factual_copy_and_daily_ledger():
    run, ai, repo = runner([monet()])
    async with image_client() as http:
        first = await run.run(DiscoveryRequest(museum="artic"), http_client=http)
        second = await run.run(DiscoveryRequest(museum="artic", rotate=False), http_client=http)
    assert ai.calls == 1
    assert first.pinterest_writes == 0
    assert first.plans and first.scheduled_plans
    copy = first.plans[0].pin_metadata
    assert "Water Lilies" in copy.title
    assert "Claude Monet" in copy.description
    assert "License: Public domain" in copy.description
    assert copy.link == "https://www.artic.edu/artworks/101"
    assert second.plans == []
    assert await repo.list_perceptual_hashes() == []
    assert await repo.list_work_identities() == []
    assert await repo.get_record("artic:101") is None


async def test_missing_ai_provider_cannot_publish():
    from pinterest_art_bot.pinterest.client import SafePinterestClient, StubPinterestClient
    from tests.test_pipeline_publish import publish_settings

    cfg = publish_settings()
    stub = StubPinterestClient()
    run = PipelineRunner(
        providers={"artic": FakeMuseumProvider([monet()])},
        settings=cfg,
        state_repo=InMemoryStateRepository(),
        pinterest_client=SafePinterestClient(stub, cfg),
    )
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic", publish=True), http_client=http)
    assert summary.pinterest_writes == 0
    assert summary.items[0].decision == PipelineDecision.AI_SKIPPED


async def test_budget_exhaustion_never_bypasses_gate():
    run, ai, _repo = runner([monet()], ai_daily_request_limit=0)
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic"), http_client=http)
    assert ai.calls == 0
    assert summary.plans == []
    assert "budget" in summary.items[0].reason


async def test_curated_dispatch_ranks_pool_and_stops_on_ambiguous(monkeypatch):
    import pinterest_art_bot.pipeline.runner as runner_module
    from pinterest_art_bot.domain.artwork import ArtworkIdentity, ImageInfo
    from pinterest_art_bot.pinterest.client import SafePinterestClient, StubPinterestClient
    from pinterest_art_bot.pinterest.models import CreateBoardRequest
    from tests.test_ai_analysis import FakeAI
    from tests.test_pipeline_publish import publish_settings

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 2, 12, 30, tzinfo=UTC)

    monkeypatch.setattr(runner_module, "datetime", Clock)

    class Scorer(FakeAI):
        async def analyze(self, request):
            import json

            from pinterest_art_bot.ai.models import ProviderResponse

            self.calls += 1
            score = 0.99 if request.canonical_id.endswith("102") else 0.71
            return ProviderResponse(payload=json.dumps(analysis_data(suitability=score)))

    first = monet()
    best = monet(
        identity=ArtworkIdentity(source="artic", source_object_id="102"),
        title="Garden",
        primary_image=ImageInfo(url="https://example.com/garden.jpg", width=800, height=800),
    )
    cfg = publish_settings(
        ai_curation_enabled=True,
        pin_media_mode="base64",
        ai_daily_cost_limit_usd=10,
        ai_max_request_cost_usd=0.1,
        ai_monthly_cost_limit_usd=3,
        perceptual_hash_enabled=False,
        cross_source_dedup_enabled=False,
    )
    repo = InMemoryStateRepository()
    stub = StubPinterestClient()
    await stub.create_board(CreateBoardRequest(name="Impressionism"))
    stub.set_ambiguous_mode(True)
    provider = Scorer()
    run = PipelineRunner(
        providers={"artic": FakeMuseumProvider([first, best])},
        settings=cfg,
        state_repo=repo,
        analysis_service=AnalysisService(provider, repo, cfg),
        pinterest_client=SafePinterestClient(stub, cfg),
    )
    async with image_client() as http:
        summary = await run.run(
            DiscoveryRequest(museum="artic", limit=2, publish=True), http_client=http
        )
        second = await run.run(
            DiscoveryRequest(museum="artic", limit=2, publish=True), http_client=http
        )
    assert provider.calls == 2
    assert summary.publish_ambiguous == 1
    assert summary.pinterest_write_attempts == 1
    assert (await repo.get_record("artic:102")).state.value == "ambiguous"
    assert await repo.get_record("artic:101") is None
    assert second.pinterest_write_attempts == 0
    assert summary.image_valid == 2


async def test_scheduler_stops_on_ambiguous_without_reconciliation(tmp_path):
    from pinterest_art_bot.pipeline.models import PipelineRunSummary
    from pinterest_art_bot.pipeline.scheduler import Scheduler
    from tests.test_pipeline_publish import publish_settings

    class Runner:
        pinterest_client = None

        async def run(self, request):
            return PipelineRunSummary(run_id="test", museum="artic", publish_ambiguous=1)

    cfg = publish_settings(
        pinterest_production_schedule_enabled=True,
        scheduler_lock_path=str(tmp_path / "test.lock"),
        scheduler_max_iterations=3,
    )
    scheduler = Scheduler(Runner(), InMemoryStateRepository(), cfg)
    result = await scheduler.run_forever()
    assert len(result) == 1
    assert result[0].ambiguous == 1


async def test_medium_source_is_reconciled_but_date_only_is_skipped():
    run, ai, _repo = runner([monet(style_raw=None)], analysis_data(evidence_fields=["artist_name"]))
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic"), http_client=http)
    assert ai.calls == 1
    assert summary.plans[0].movement_confidence == 0.95
    run, ai, _repo = runner([monet(style_raw=None, artist_name=None, year_start=1900)])
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic"), http_client=http)
    assert ai.calls == 0
    assert summary.plans == []


async def test_source_content_risk_and_lifetime_history_skip_before_ai():
    from pinterest_art_bot.domain.publication import PublicationRecord, PublicationState

    run, ai, repo = runner([monet(title="Study of a Nude")])
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic"), http_client=http)
    assert ai.calls == 0
    assert "source_content_risk" in summary.items[0].reason
    run, ai, repo = runner([monet()])
    await repo.save_record(
        PublicationRecord(artwork_canonical_id="artic:101", state=PublicationState.PUBLISHED)
    )
    async with image_client() as http:
        summary = await run.run(DiscoveryRequest(museum="artic"), http_client=http)
    assert ai.calls == 0
    assert summary.items[0].decision == PipelineDecision.ALREADY_PUBLISHED
