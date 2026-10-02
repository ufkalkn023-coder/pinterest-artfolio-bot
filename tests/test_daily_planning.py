from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from pydantic import ValidationError

from pinterest_art_bot.curation.planning import (
    DailyPlanner,
    PlanningPolicy,
    RankedCandidate,
    ScheduledPlan,
)
from pinterest_art_bot.pipeline.models import DryRunPlan


def candidate(
    artwork_id: str,
    *,
    board: str = "baroque",
    artist: str = "artist",
    score: float = 0.5,
    image_hash: str | None = None,
) -> RankedCandidate:
    plan = DryRunPlan(
        artwork_id=artwork_id,
        title=artwork_id,
        movement="baroque",
        movement_confidence=0.9,
        confidence_level="high",
        board_key=board,
        board_name=board,
        image_url="https://example.test/image.jpg",
        image_sha256=image_hash or sha256(artwork_id.encode()).hexdigest(),
        rights_status="public_domain",
        rights_reason="public domain",
    )
    return RankedCandidate(
        plan=plan,
        score=score,
        artist_key=artist,
        image_perceptual_hash=None,
    )


def test_policy_rejects_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        PlanningPolicy(daily_target=101)


def test_daily_target_creates_evenly_spaced_utc_opportunities() -> None:
    plan = DailyPlanner(PlanningPolicy(daily_target=24)).select(
        [], now=datetime(2026, 10, 2, 0, tzinfo=UTC)
    )

    assert len(plan.opportunities) == 24
    assert plan.opportunities[1] - plan.opportunities[0] == timedelta(hours=1)
    assert all(opportunity.tzinfo == UTC for opportunity in plan.opportunities)


def test_select_applies_per_run_limit_and_schedule_is_stable_by_id_on_score_tie() -> None:
    planner = DailyPlanner(PlanningPolicy(daily_target=24, per_run_limit=1))
    plan = planner.select(
        [candidate("met:2"), candidate("met:1")],
        now=datetime(2026, 10, 2, 0, tzinfo=UTC),
    )

    assert len(plan.selected) == 1
    assert plan.selected[0].plan.artwork_id == "met:1"
    assert plan.selected[0].scheduled_at == datetime(2026, 10, 2, 1, tzinfo=UTC)


def test_daily_write_limit_and_existing_schedule_apply_across_invocations() -> None:
    planner = DailyPlanner(PlanningPolicy(daily_target=24, per_run_limit=3))
    first = planner.select(
        [candidate(f"met:{i}") for i in range(4)],
        now=datetime(2026, 10, 2, 0, tzinfo=UTC),
        daily_write_limit=2,
    )
    second = planner.select(
        [candidate(f"met:{i}") for i in range(4, 8)],
        now=datetime(2026, 10, 2, 0, tzinfo=UTC),
        existing=first.selected,
        daily_write_limit=2,
    )

    assert len(first.selected) == 2
    assert len(second.selected) == 0
    assert second.skipped == 4


def test_same_day_identity_and_hash_duplicates_are_skipped() -> None:
    planner = DailyPlanner(PlanningPolicy(per_run_limit=10))
    existing = ScheduledPlan(
        plan=candidate("met:existing", image_hash="a" * 64).plan,
        scheduled_at=datetime(2026, 10, 2, 1, tzinfo=UTC),
        score=0.5,
    )

    result = planner.select(
        [
            candidate("met:existing", image_hash="b" * 64),
            candidate("met:new", image_hash="a" * 64),
        ],
        now=datetime(2026, 10, 2, 0, tzinfo=UTC),
        existing=[existing],
    )

    assert result.selected == []
    assert result.skipped == 2
    assert result.skipped_reasons == {"duplicate_artwork": 1, "duplicate_image": 1}


def test_missed_slots_are_not_filled_as_catch_up_burst_and_spacing_is_respected() -> None:
    planner = DailyPlanner(PlanningPolicy(per_run_limit=10, min_spacing_seconds=7200))
    result = planner.select(
        [candidate("met:1"), candidate("met:2")],
        now=datetime(2026, 10, 2, 4, 30, tzinfo=UTC),
        existing=[
            ScheduledPlan(
                plan=candidate("met:old").plan,
                scheduled_at=datetime(2026, 10, 2, 3, tzinfo=UTC),
                score=0.5,
            )
        ],
    )

    assert [item.scheduled_at for item in result.selected] == [
        datetime(2026, 10, 2, 5, tzinfo=UTC),
        datetime(2026, 10, 2, 7, tzinfo=UTC),
    ]


def test_planner_rejects_naive_now() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        DailyPlanner().select([], now=datetime(2026, 10, 2))


def test_greedy_selection_balances_boards_and_artists_within_caps() -> None:
    planner = DailyPlanner(
        PlanningPolicy(daily_target=4, per_run_limit=4, max_per_board=1, max_per_artist=1)
    )
    result = planner.select(
        [
            candidate("met:a", board="baroque", artist="shared", score=0.99),
            candidate("met:b", board="baroque", artist="artist-b", score=0.90),
            candidate("met:c", board="impressionism", artist="shared", score=0.80),
            candidate("met:d", board="impressionism", artist="artist-d", score=0.70),
        ],
        now=datetime(2026, 10, 2, 0, tzinfo=UTC),
    )

    assert {item.plan.artwork_id for item in result.selected} == {"met:a", "met:d"}
    assert result.skipped_reasons == {"board_cap": 1, "artist_cap": 1}


def test_candidate_pool_is_bounded_before_selection() -> None:
    planner = DailyPlanner(PlanningPolicy(candidate_pool_limit=1, per_run_limit=3))
    result = planner.select(
        [candidate("met:low", score=0.1), candidate("met:high", score=0.9)],
        now=datetime(2026, 10, 2, 0, tzinfo=UTC),
    )

    assert [item.plan.artwork_id for item in result.selected] == ["met:high"]
    assert result.skipped_reasons == {"candidate_pool_limit": 1}


def test_midnight_current_slot_can_select_full_daily_target() -> None:
    planner = DailyPlanner(
        PlanningPolicy(
            daily_target=24,
            per_run_limit=24,
            candidate_pool_limit=24,
            max_per_board=100,
            max_per_artist=100,
        )
    )
    now = datetime(2026, 10, 2, 0, tzinfo=UTC)
    result = planner.select(
        [
            candidate(
                f"met:{index}",
                board=f"board-{index}",
                artist=f"artist-{index}",
            )
            for index in range(24)
        ],
        now=now,
        include_current=True,
    )

    assert len(result.selected) == 24
    assert result.selected[0].scheduled_at == now


@pytest.mark.parametrize("phash, expected", [("123456789abcdef0", 1), ("0" * 16, 2), ("f" * 16, 2)])
def test_planner_uses_only_informative_perceptual_hashes(phash, expected):
    candidates = [
        candidate(f"met:{i}").model_copy(update={"image_perceptual_hash": phash}) for i in range(2)
    ]
    result = DailyPlanner(PlanningPolicy(per_run_limit=2)).select(
        candidates, now=datetime(2026, 10, 2, 0, tzinfo=UTC)
    )
    assert len(result.selected) == expected
