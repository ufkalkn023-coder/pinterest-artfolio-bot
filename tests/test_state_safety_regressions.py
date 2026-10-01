"""Regression coverage for durable state, dry-run isolation, and safe retries."""

import asyncio
import hashlib
import threading
from datetime import UTC, datetime, timedelta

import pytest

from pinterest_art_bot.domain.publication import BoardTarget, PublicationRecord, PublicationState
from pinterest_art_bot.domain.work_identity import WorkIdentity
from pinterest_art_bot.pinterest.client import SafePinterestClient, StubPinterestClient
from pinterest_art_bot.pinterest.models import CreateBoardRequest
from pinterest_art_bot.pipeline.models import DiscoveryRequest
from pinterest_art_bot.pipeline.runner import PipelineRunner
from pinterest_art_bot.pipeline.scheduler import Scheduler
from pinterest_art_bot.state.repository import InMemoryStateRepository
from pinterest_art_bot.state.sqlite import SqliteStateRepository
from tests.conftest import FakeMuseumProvider
from tests.test_pipeline_publish import (
    build_runner,
    image_client,
    monet,
    publish_settings,
    unique_jpeg,
)


def test_publication_commits_are_synchronized_before_returning(tmp_path):
    repo = SqliteStateRepository(tmp_path / "state.db")
    try:
        assert repo._conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        repo.close()


@pytest.mark.parametrize("worker_fails", [False, True])
async def test_cancelled_database_worker_finishes_before_lock_release(tmp_path, worker_fails):
    repo = SqliteStateRepository(tmp_path / "state.db")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    finished = asyncio.Event()
    release_worker = threading.Event()
    second_entered = asyncio.Event()

    def first_operation():
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release_worker.wait(5), "test did not release its database worker"
            if worker_fails:
                raise ValueError("database worker failed")
            repo._conn.execute("INSERT INTO cursors VALUES ('first', 1, 'now')")
            repo._conn.commit()
        finally:
            loop.call_soon_threadsafe(finished.set)

    def second_operation():
        loop.call_soon_threadsafe(second_entered.set)
        return repo._conn.execute("SELECT count(*) FROM cursors").fetchone()[0]

    first = asyncio.create_task(repo._run(first_operation))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        first.cancel()
        await asyncio.sleep(0)
        assert not first.done(), "cancellation released the lock with its worker still running"
        first.cancel()  # A repeated Ctrl-C/cancel must not interrupt draining.
        second = asyncio.create_task(repo._run(second_operation))
        await asyncio.sleep(0)
        assert not first.done()
        assert not second_entered.is_set()
        release_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 2)
        assert await asyncio.wait_for(second, 2) == (0 if worker_fails else 1)
        assert finished.is_set()
    finally:
        release_worker.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        await asyncio.wait_for(finished.wait(), 2)
        repo.close()


@pytest.mark.parametrize("publish", [False, True])
async def test_housekeeping_preserves_dry_run_state_and_recovers_publish_state(tmp_path, publish):
    repo = SqliteStateRepository(tmp_path / "state.db")
    old = datetime.now(UTC) - timedelta(days=365)
    try:
        for state in (PublicationState.RESERVED, PublicationState.PUBLISHING):
            record = PublicationRecord(artwork_canonical_id=f"met:{state.value}", state=state)
            record.updated_at = old
            await repo.save_record(record)
            await repo.reserve_artwork(record.artwork_canonical_id, "old-run")
        rejected = PublicationRecord(
            artwork_canonical_id="met:denied",
            state=PublicationState.RIGHTS_DENIED,
            discovered_at=old,
            image_sha256="denied-sha",
            image_perceptual_hash="0123456789abcdef",
        )
        await repo.save_record(rejected)
        await repo.record_work_identity(
            "denied-key",
            "met:denied",
            WorkIdentity(frozenset({"monet"}), frozenset({"old", "work"})),
        )
        await repo.record_dry_run_plan("old-plan", "old-run", {"artwork_id": "old-plan"})
        await repo.save_run("old-run", {"finished_at": old.isoformat()})
        with repo._conn:
            repo._conn.execute("UPDATE reservations SET reserved_at = ?", (old.isoformat(),))
            repo._conn.execute("UPDATE dry_run_plans SET created_at = ?", (old.isoformat(),))
        tables = (
            "publications",
            "reservations",
            "image_hashes",
            "image_perceptual_hashes",
            "work_identities",
        )
        before = {table: list(repo._conn.execute(f"SELECT * FROM {table}")) for table in tables}
        runner = PipelineRunner(
            providers={"fake_museum": FakeMuseumProvider([])},
            state_repo=repo,
            settings=publish_settings(),
            pinterest_client=SafePinterestClient(StubPinterestClient(), publish_settings()),
        )
        summary = await runner.run(DiscoveryRequest(museum="fake_museum", publish=publish))
        assert summary.errors == 0
        if publish:
            assert (await repo.get_record("met:reserved")).state == PublicationState.FAILED
            assert (await repo.get_record("met:publishing")).state == PublicationState.AMBIGUOUS
            for table in tables[1:]:
                assert list(repo._conn.execute(f"SELECT * FROM {table}")) == [], table
        else:
            for table in tables:
                assert list(repo._conn.execute(f"SELECT * FROM {table}")) == before[table], table
        assert await repo.get_dry_run_plan("old-plan") is None
        assert [run["run_id"] for run in await repo.list_runs()] == [summary.run_id]
    finally:
        repo.close()


@pytest.mark.parametrize("state", [PublicationState.FAILED, PublicationState.RECONCILED])
@pytest.mark.parametrize("same_id", [True, False])
async def test_retry_ignores_its_own_exact_hash_but_blocks_another_artwork(state, same_id):
    repo = InMemoryStateRepository()
    artwork = monet()
    image_url = artwork.primary_image.url
    record = PublicationRecord(
        artwork_canonical_id=artwork.canonical_id if same_id else "met:other",
        state=state,
        image_sha256=hashlib.sha256(unique_jpeg(image_url)).hexdigest(),
    )
    await repo.save_record(record)
    client = StubPinterestClient()
    await client.create_board(CreateBoardRequest(name="Impressionism"))
    runner = build_runner(publish_settings(), [artwork], client, repo)
    async with image_client() as http_client:
        summary = await runner.run(
            DiscoveryRequest(museum="artic", publish=True, rotate=False),
            http_client=http_client,
        )
    assert summary.published == (1 if same_id else 0)
    assert summary.duplicates_image_hash == (0 if same_id else 1)


async def test_scheduler_reconciliation_uses_configured_record_and_page_budgets():
    repo = InMemoryStateRepository()
    scans = []

    class LimitedClient(StubPinterestClient):
        async def list_board_pins(self, board_id, *, limit=None, max_pages=10):
            scans.append((board_id, max_pages))
            return []

    for artwork_id in ("met:first", "met:second"):
        await repo.save_record(
            PublicationRecord(
                artwork_canonical_id=artwork_id,
                state=PublicationState.AMBIGUOUS,
                board_target=BoardTarget(
                    board_key="impressionism", board_name="Impressionism", board_id="test-board"
                ),
                link=f"https://museum.example/{artwork_id}",
            )
        )
    client = LimitedClient()
    settings = publish_settings(reconcile_max_records=1, reconcile_max_pages_per_board=1)
    runner = build_runner(settings, [], client, repo)
    await Scheduler(runner, repo, settings)._reconcile()
    assert scans == [("test-board", 1)]
    assert (await repo.get_record("met:first")).state == PublicationState.RECONCILED
    assert (await repo.get_record("met:second")).state == PublicationState.AMBIGUOUS
