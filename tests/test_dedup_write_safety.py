"""Publication deduplication stays durable before non-idempotent writes."""

import asyncio

import pytest
from PIL import Image, ImageDraw

from pinterest_art_bot.domain.artwork import ArtworkIdentity, ImageInfo
from pinterest_art_bot.domain.publication import PublicationState
from pinterest_art_bot.pinterest.client import StubPinterestClient
from pinterest_art_bot.pinterest.errors import PinterestAmbiguousWriteError, PinterestError
from pinterest_art_bot.pinterest.models import CreateBoardRequest, CreatePinRequest, PinterestPin
from pinterest_art_bot.pipeline.models import DiscoveryRequest, PipelineDecision
from pinterest_art_bot.state.sqlite import SqliteStateRepository
from tests.test_pipeline_publish import _encode, build_runner, image_client, monet, publish_settings


def photograph(*, reverse: bool = False, quality: int = 95) -> bytes:
    image = Image.new("RGB", (800, 800), "black" if reverse else "white")
    ImageDraw.Draw(image).rectangle((400, 0, 799, 799), fill="white" if reverse else "black")
    return _encode(image, quality)


class YieldingClient(StubPinterestClient):
    def __init__(self):
        super().__init__()
        self.write_attempts = 0

    async def create_pin(self, request: CreatePinRequest) -> PinterestPin:
        self.write_attempts += 1
        await asyncio.sleep(0)
        return await super().create_pin(request)


@pytest.mark.parametrize("signal", ["exact", "near", "work"])
async def test_two_ids_for_one_work_make_only_one_write(signal):
    repo = SqliteStateRepository(":memory:")
    client = YieldingClient()
    await client.create_board(CreateBoardRequest(name="Impressionism"))
    first = monet()
    second = monet(
        identity=ArtworkIdentity(source="artic", source_object_id="102"),
        title=first.title if signal == "work" else "Another river landscape",
        primary_image=ImageInfo(url="https://example.com/second.jpg", width=800, height=800),
    )
    runner = build_runner(
        publish_settings(pipeline_max_concurrency=4), [first, second], client, repo
    )
    images = {
        first.best_image_url: photograph(),
        second.best_image_url: photograph(
            reverse=signal == "work", quality=85 if signal == "near" else 95
        ),
    }
    try:
        async with image_client(images) as http:
            summary = await runner.run(
                DiscoveryRequest(museum="artic", limit=2, publish=True), http_client=http
            )
        assert summary.published == 1
        assert client.write_attempts == 1
        assert (
            summary.items[1].decision
            == {
                "exact": PipelineDecision.DUPLICATE_IMAGE_HASH,
                "near": PipelineDecision.DUPLICATE_NEAR_MATCH,
                "work": PipelineDecision.DUPLICATE_WORK,
            }[signal]
        )
    finally:
        repo.close()


@pytest.mark.parametrize("failure", ["cancelled", "unexpected_response", "save_after_post"])
async def test_unexpected_publication_exit_stops_later_candidates_in_same_run(failure):
    class FailingSaveRepository(SqliteStateRepository):
        async def save_record(self, record):
            if failure == "save_after_post" and record.state == PublicationState.PUBLISHED:
                raise RuntimeError("publication commit failed after POST")
            await super().save_record(record)

    class UncertainClient(StubPinterestClient):
        def __init__(self):
            super().__init__()
            self.write_attempts = 0

        async def create_pin(self, request: CreatePinRequest) -> PinterestPin:
            self.write_attempts += 1
            if self.write_attempts == 1:
                if failure == "cancelled":
                    raise asyncio.CancelledError
                pin = await super().create_pin(request)
                if failure == "unexpected_response":
                    raise RuntimeError("unexpected response handling failure after POST")
                return pin
            return await super().create_pin(request)

    repo = FailingSaveRepository(":memory:")
    client = UncertainClient()
    await client.create_board(CreateBoardRequest(name="Impressionism"))
    first = monet()
    second = monet(
        identity=ArtworkIdentity(source="met", source_object_id="202"),
        primary_image=ImageInfo(url="https://example.com/second.jpg", width=800, height=800),
    )
    runner = build_runner(publish_settings(), [first, second], client, repo)
    try:
        async with image_client(
            {first.best_image_url: photograph(), second.best_image_url: photograph(reverse=True)}
        ) as http:
            summary = await runner.run(
                DiscoveryRequest(museum="artic", limit=2, publish=True), http_client=http
            )
        assert client.write_attempts == 1
        assert summary.items[0].decision == PipelineDecision.ERROR
        assert summary.items[1].decision == PipelineDecision.ERROR
        first_record = await repo.get_record(first.canonical_id)
        assert first_record is not None
        assert first_record.state == PublicationState.PUBLISHING
        assert await repo.get_record(second.canonical_id) is None
    finally:
        repo.close()


@pytest.mark.parametrize("outcome", ["ambiguous", "cancelled"])
async def test_uncertain_write_retains_work_identity_for_different_catalogue_id(outcome):
    repo = SqliteStateRepository(":memory:")

    class UncertainClient(StubPinterestClient):
        async def create_pin(self, request: CreatePinRequest) -> PinterestPin:
            if outcome == "cancelled":
                raise asyncio.CancelledError
            raise PinterestAmbiguousWriteError("response lost")

    client = UncertainClient()
    await client.create_board(CreateBoardRequest(name="Impressionism"))
    first = monet()
    settings = publish_settings()
    runner = build_runner(settings, [first], client, repo)
    try:
        async with image_client({first.best_image_url: photograph()}) as http:
            if outcome == "cancelled":
                summary = await runner.run(
                    DiscoveryRequest(museum="artic", limit=1, publish=True), http_client=http
                )
                assert summary.errors == 1
            else:
                summary = await runner.run(
                    DiscoveryRequest(museum="artic", limit=1, publish=True), http_client=http
                )
                assert summary.publish_ambiguous == 1
        record = await repo.get_record(first.canonical_id)
        assert record is not None
        assert record.state in {PublicationState.PUBLISHING, PublicationState.AMBIGUOUS}

        second = monet(
            identity=ArtworkIdentity(source="met", source_object_id="202"),
            primary_image=ImageInfo(url="https://example.com/other.jpg", width=800, height=800),
        )
        fresh_client = StubPinterestClient()
        await fresh_client.create_board(CreateBoardRequest(name="Impressionism"))
        fresh_runner = build_runner(settings, [second], fresh_client, repo)
        async with image_client({second.best_image_url: photograph(reverse=True)}) as http:
            summary = await fresh_runner.run(
                DiscoveryRequest(museum="artic", limit=1, publish=True), http_client=http
            )
        assert summary.published == 0
        assert summary.items[0].decision == PipelineDecision.DUPLICATE_WORK
    finally:
        repo.close()


async def test_failed_same_id_can_retry_with_its_own_durable_identity():
    repo = SqliteStateRepository(":memory:")

    class OnceFailingClient(StubPinterestClient):
        failed = False

        async def create_pin(self, request: CreatePinRequest) -> PinterestPin:
            if not self.failed:
                self.failed = True
                raise PinterestError("definitive rejection")
            return await super().create_pin(request)

    client = OnceFailingClient()
    await client.create_board(CreateBoardRequest(name="Impressionism"))
    artwork = monet()
    runner = build_runner(publish_settings(), [artwork], client, repo)
    try:
        async with image_client({artwork.best_image_url: photograph()}) as http:
            first = await runner.run(
                DiscoveryRequest(museum="artic", limit=1, publish=True), http_client=http
            )
            second = await runner.run(
                DiscoveryRequest(museum="artic", limit=1, publish=True), http_client=http
            )
        assert first.publish_failed == 1
        assert second.published == 1
    finally:
        repo.close()


@pytest.mark.parametrize("entrypoint", ["runner", "runner_late_history", "publication_service"])
async def test_archived_publication_history_blocks_writes_without_active_record(entrypoint):
    class ArchiveRepository(SqliteStateRepository):
        checks = 0

        async def artwork_was_published(self, artwork_id: str) -> bool:
            self.checks += 1
            if entrypoint == "runner_late_history" and self.checks == 1:
                return False
            return artwork_id == "artic:101"

    repo = ArchiveRepository(":memory:")
    client = StubPinterestClient()
    await client.create_board(CreateBoardRequest(name="Impressionism"))
    artwork = monet()
    runner = build_runner(publish_settings(), [artwork], client, repo)
    try:
        if entrypoint.startswith("runner"):
            async with image_client({artwork.best_image_url: photograph()}) as http:
                summary = await runner.run(
                    DiscoveryRequest(museum="artic", limit=1, publish=True), http_client=http
                )
            assert summary.published == 0
            assert summary.duplicates_published == 1
            result = summary.items[0]
        else:
            assert runner.publisher is not None
            runner.publisher.set_remote_board_ids({"impressionism": "1000"})
            rights = runner.rights_evaluator.evaluate(artwork)
            classification = runner.classifier.classify(artwork)
            target = runner.router.route(classification).target
            assert target is not None
            result = await runner.publisher.publish(
                artwork=artwork,
                run_id="archive-test",
                budget=10,
                rights_eval=rights,
                classification=classification,
                target_board=target,
                pin_meta=runner.pin_composer.compose(artwork, "impressionism", rights, target),
                image_url=artwork.best_image_url or "",
                image_sha256="archive-image",
                perceptual_hash=None,
            )
        assert result.decision == PipelineDecision.ALREADY_PUBLISHED
        assert await repo.get_record(artwork.canonical_id) is None
    finally:
        repo.close()
