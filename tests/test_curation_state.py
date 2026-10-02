"""Persistence contract tests for AI analysis, budgets, plans, and metrics."""

import asyncio
from datetime import UTC, datetime

import pytest

from pinterest_art_bot.curation.planning import ScheduledPlan
from pinterest_art_bot.domain.publication import BoardTarget, PublicationRecord, PublicationState
from pinterest_art_bot.pipeline.models import DryRunPlan
from pinterest_art_bot.state.repository import InMemoryStateRepository
from pinterest_art_bot.state.sqlite import SqliteStateRepository


@pytest.fixture(params=["memory", "sqlite"])
def state(request, tmp_path):
    if request.param == "memory":
        repo = InMemoryStateRepository()
    else:
        repo = SqliteStateRepository(tmp_path / "curation-state.db")
    yield repo
    repo.close()


def plan_data(
    artwork_id: str = "met:1",
    *,
    image_sha256: str | None = None,
    board_key: str = "baroque",
    artist_key: str = "artist:1",
    scheduled_at: str = "2026-10-02T10:00:00+00:00",
) -> dict:
    plan = DryRunPlan(
        artwork_id=artwork_id,
        title=artwork_id,
        movement="baroque",
        movement_confidence=0.95,
        confidence_level="high",
        board_key=board_key,
        board_name=board_key,
        image_url="https://example.test/image.jpg",
        image_sha256=image_sha256 or ("a" * 63 + str(int(artwork_id[-1], 36) % 16)),
        rights_status="public_domain",
        rights_reason="public domain",
    )
    scheduled = ScheduledPlan(
        plan=plan,
        scheduled_at=datetime.fromisoformat(scheduled_at),
        score=0.8,
    )
    return {
        **scheduled.model_dump(mode="json"),
        "artist_key": artist_key,
    }


def published_record(artwork_id: str, published_at: datetime) -> PublicationRecord:
    record = PublicationRecord(
        artwork_canonical_id=artwork_id,
        state=PublicationState.PUBLISHED,
        pin_id=f"pin-{artwork_id}",
        pin_url=f"https://pinterest.example/pin/{artwork_id}",
        board_target=BoardTarget(board_key="baroque", board_name="Baroque Art"),
        published_at=published_at,
    )
    return record


async def reserve(repo, data, *, daily=10, board=10, artist=10, day="2026-10-02"):
    return await repo.reserve_daily_plan(day, data, daily, board, artist)


async def test_ai_cache_round_trip(state):
    value = {"classification": "baroque", "score": 0.93}
    await state.save_ai_analysis("art:met:1:v1", value)
    assert await state.get_ai_analysis("art:met:1:v1") == value
    assert await state.get_ai_analysis("missing") is None


async def test_ai_budget_enforces_request_and_cost_limits(state):
    day = "2026-10-02"
    assert await state.reserve_ai_budget(day, 3, 0.20, 0.10, 2) is True
    assert await state.reserve_ai_budget(day, 3, 0.20, 0.10, 2) is True
    assert await state.reserve_ai_budget(day, 3, 0.20, 0.01, 2) is False

    cost_day = "2026-10-03"
    assert await state.reserve_ai_budget(cost_day, 5, 0.15, 0.10, 5) is True
    assert await state.reserve_ai_budget(cost_day, 5, 0.15, 0.06, 5) is False


async def test_ai_reservation_survives_unreported_failed_request(state):
    day = "2026-10-04"
    assert await state.reserve_ai_budget(day, 1, 0.10, 0.10, 1) is True
    # No usage is recorded, modeling a failure/cancellation after reservation.
    assert await state.reserve_ai_budget(day, 1, 0.10, 0.01, 1) is False
    usage = await state.ai_usage(day)
    assert usage["requests"] == 1
    assert usage["reserved_cost"] == pytest.approx(0.10)


async def test_ai_usage_accumulates_known_token_totals(state):
    day = "2026-10-05"
    await state.reserve_ai_budget(day, 3, 1.0, 0.1, 3)
    await state.record_ai_usage(day, 12, 7)
    await state.record_ai_usage(day, 5, 9)
    usage = await state.ai_usage(day)
    assert usage["input_tokens"] == 17
    assert usage["output_tokens"] == 16


async def test_daily_plan_round_trip_enforces_board_artist_and_day_caps(state):
    day = "2026-10-02"
    original = plan_data()
    assert await reserve(state, original, daily=2, board=1, artist=2, day=day) is True
    saved = await state.daily_plans(day)
    assert len(saved) == 1
    assert saved[0]["plan"]["artwork_id"] == "met:1"
    assert saved[0]["artist_key"] == "artist:1"

    assert (
        await reserve(
            state,
            plan_data("met:2", board_key="baroque", artist_key="artist:2"),
            daily=2,
            board=1,
            artist=2,
            day=day,
        )
        is False
    )
    assert (
        await reserve(
            state,
            plan_data("met:3", board_key="rococo", artist_key="artist:1"),
            daily=2,
            board=2,
            artist=1,
            day=day,
        )
        is False
    )
    assert (
        await reserve(
            state,
            plan_data("met:4", board_key="rococo", artist_key="artist:4"),
            daily=1,
            board=2,
            artist=2,
            day=day,
        )
        is False
    )


@pytest.mark.parametrize(
    "duplicate",
    [
        plan_data("met:1", image_sha256="1" * 64, scheduled_at="2026-10-02T10:00:00+00:00"),
        plan_data("met:2", image_sha256="1" * 64, scheduled_at="2026-10-02T11:00:00+00:00"),
        plan_data("met:3", image_sha256="3" * 64, scheduled_at="2026-10-02T10:00:00+00:00"),
    ],
)
async def test_daily_plan_rejects_duplicate_artwork_hash_or_slot(state, duplicate):
    assert (
        await reserve(
            state,
            plan_data("met:1", image_sha256="1" * 64),
            day="2026-10-02",
        )
        is True
    )
    assert await reserve(state, duplicate, day="2026-10-02") is False


async def test_metric_snapshot_round_trip_and_artwork_filter(state):
    first = {"artwork_id": "met:1", "captured_at": "2026-10-02", "saves": 7}
    second = {"artwork_id": "met:2", "captured_at": "2026-10-02", "saves": 3}
    await state.save_metric_snapshot("snapshot:1", first)
    await state.save_metric_snapshot("snapshot:2", second)
    assert await state.metric_snapshots("met:1") == [first]


async def test_sqlite_curation_data_survives_reopen(tmp_path):
    path = tmp_path / "durable-curation.db"
    first = SqliteStateRepository(path)
    cache = {"movement": "impressionism"}
    await first.save_ai_analysis("cache-key", cache)
    assert await reserve(first, plan_data(), day="2026-10-02") is True
    await first.save_metric_snapshot("metric-key", {"artwork_id": "met:1", "saves": 11})
    await first.reserve_ai_budget("2026-10-02", 2, 1.0, 0.25, 2)
    first.close()

    second = SqliteStateRepository(path)
    assert await second.get_ai_analysis("cache-key") == cache
    assert (await second.daily_plans("2026-10-02"))[0]["plan"]["artwork_id"] == "met:1"
    assert await second.metric_snapshots("met:1") == [{"artwork_id": "met:1", "saves": 11}]
    assert (await second.ai_usage("2026-10-02"))["reserved_cost"] == pytest.approx(0.25)
    second.close()


async def test_sqlite_budget_reservation_is_atomic_across_connections(tmp_path):
    path = tmp_path / "concurrent-budget.db"
    first = SqliteStateRepository(path)
    second = SqliteStateRepository(path)
    results = await asyncio.gather(
        first.reserve_ai_budget("2026-10-02", 1, 1.0, 0.5, 10),
        second.reserve_ai_budget("2026-10-02", 1, 1.0, 0.5, 10),
    )
    assert sorted(results) == [False, True]
    usage = await first.ai_usage("2026-10-02")
    assert usage["requests"] == 1
    assert usage["reserved_cost"] == pytest.approx(0.5)
    first.close()
    second.close()


async def test_pin_attempt_spacing_is_enforced_across_midnight(state):
    assert (
        await state.reserve_pin_attempt(
            datetime(2026, 10, 2, 0, 59, tzinfo=UTC), daily_limit=10, min_spacing_seconds=3600
        )
        is True
    )
    assert (
        await state.reserve_pin_attempt(
            datetime(2026, 10, 2, 1, 1, tzinfo=UTC), daily_limit=10, min_spacing_seconds=3600
        )
        is False
    )
    assert await state.pin_attempt_count("2026-10-02") == 1


async def test_pin_attempt_count_includes_failed_write_reservation(state):
    now = datetime(2026, 10, 2, 12, tzinfo=UTC)
    assert await state.reserve_pin_attempt(now, daily_limit=1, min_spacing_seconds=0) is True
    # A subsequent Pinterest write can fail definitively; the consumed attempt
    # still counts toward the daily safety limit.
    assert await state.pin_attempt_count("2026-10-02") == 1
    assert (
        await state.reserve_pin_attempt(
            datetime(2026, 10, 2, 13, tzinfo=UTC), daily_limit=1, min_spacing_seconds=0
        )
        is False
    )


async def test_sqlite_pin_attempt_limit_survives_reopen(tmp_path):
    path = tmp_path / "pin-attempts.db"
    first = SqliteStateRepository(path)
    now = datetime(2026, 10, 2, 12, tzinfo=UTC)
    assert await first.reserve_pin_attempt(now, daily_limit=1, min_spacing_seconds=0) is True
    first.close()

    second = SqliteStateRepository(path)
    assert await second.pin_attempt_count("2026-10-02") == 1
    assert (
        await second.reserve_pin_attempt(
            datetime(2026, 10, 2, 13, tzinfo=UTC), daily_limit=1, min_spacing_seconds=0
        )
        is False
    )
    second.close()


async def test_sqlite_pin_attempt_limit_is_atomic_across_connections(tmp_path):
    path = tmp_path / "concurrent-pin-attempts.db"
    first = SqliteStateRepository(path)
    second = SqliteStateRepository(path)
    now = datetime(2026, 10, 2, 12, tzinfo=UTC)
    results = await asyncio.gather(
        first.reserve_pin_attempt(now, daily_limit=1, min_spacing_seconds=0),
        second.reserve_pin_attempt(now, daily_limit=1, min_spacing_seconds=0),
    )
    assert sorted(results) == [False, True]
    assert await first.pin_attempt_count("2026-10-02") == 1
    first.close()
    second.close()


async def test_existing_published_today_initializes_and_exhausts_attempt_limit(state):
    published_at = datetime(2026, 10, 2, 10, tzinfo=UTC)
    await state.save_record(published_record("met:published", published_at))

    assert (
        await state.reserve_pin_attempt(
            datetime(2026, 10, 2, 11, tzinfo=UTC), daily_limit=1, min_spacing_seconds=0
        )
        is False
    )
    assert await state.pin_attempt_count("2026-10-02") == 1


async def test_published_record_after_reserved_attempt_is_not_double_counted(state):
    published_at = datetime(2026, 10, 2, 10, tzinfo=UTC)
    await state.save_record(published_record("met:published", published_at))

    attempt_at = datetime(2026, 10, 2, 12, tzinfo=UTC)
    assert await state.reserve_pin_attempt(attempt_at, daily_limit=2, min_spacing_seconds=0) is True
    assert await state.pin_attempt_count("2026-10-02") == 2

    await state.save_record(published_record("met:new", attempt_at))
    assert await state.pin_attempt_count("2026-10-02") == 2


async def test_recent_published_record_is_spacing_baseline_on_first_attempt(state):
    yesterday = datetime(2026, 10, 1, 23, 30, tzinfo=UTC)
    await state.save_record(published_record("met:yesterday", yesterday))

    assert (
        await state.reserve_pin_attempt(
            datetime(2026, 10, 2, 0, 15, tzinfo=UTC), daily_limit=5, min_spacing_seconds=3600
        )
        is False
    )
    assert await state.pin_attempt_count("2026-10-02") == 0


async def test_published_offset_timestamp_is_counted_on_its_utc_day(state):
    local_timestamp = datetime.fromisoformat("2026-10-02T00:30:00+02:00")
    await state.save_record(published_record("met:offset", local_timestamp))

    assert (
        await state.reserve_pin_attempt(
            datetime(2026, 10, 1, 23, tzinfo=UTC), daily_limit=1, min_spacing_seconds=0
        )
        is False
    )
    assert await state.pin_attempt_count("2026-10-01") == 1


@pytest.mark.parametrize(
    "phash, accepted", [("123456789abcdef0", False), ("0" * 16, True), ("f" * 16, True)]
)
async def test_atomic_plan_admission_checks_informative_perceptual_hash(state, phash, accepted):
    first = plan_data("met:1")
    second = plan_data("met:2", scheduled_at="2026-10-02T11:00:00+00:00")
    first["image_perceptual_hash"] = phash
    second["image_perceptual_hash"] = phash.upper()
    assert await reserve(state, first) is True
    assert await reserve(state, second) is accepted


async def test_zero_cost_budget_never_allows_even_tiny_reservations(state):
    assert await state.reserve_ai_budget("2026-10-02", 10, 0, 1e-10, 10) is False
