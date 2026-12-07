from datetime import UTC, date, datetime, timedelta

import pytest

from pinterest_art_bot.analytics.models import PinMetricSnapshot
from pinterest_art_bot.curation.optimizer import (
    GrowthOptimizationPolicy,
    GrowthOptimizer,
    board_performance,
)
from pinterest_art_bot.curation.planning import RankedCandidate
from pinterest_art_bot.pipeline.models import DryRunPlan


def candidate(artwork_id: str, board_id: str | None, score: float = 0.5) -> RankedCandidate:
    return RankedCandidate(
        plan=DryRunPlan(
            artwork_id=artwork_id,
            title=artwork_id,
            movement="unknown",
            movement_confidence=0.9,
            confidence_level="HIGH",
            board_key=artwork_id,
            board_name=artwork_id,
            board_id=board_id,
            image_url="https://example.test/image.jpg",
            image_sha256=artwork_id.ljust(64, "0")[:64],
            rights_status="public_domain",
            rights_reason="verified",
        ),
        score=score,
        artist_key=artwork_id,
    )


def snapshot(
    pin: str, board: str, impressions: int, saves: int, days_ago: int = 2
) -> PinMetricSnapshot:
    end = date(2026, 10, 2) - timedelta(days=days_ago)
    return PinMetricSnapshot(
        pin_id=pin,
        artwork_id=f"met:{pin}",
        board_id=board,
        interval_start=end - timedelta(days=6),
        interval_end=end,
        observed_at=datetime(2026, 10, 2, tzinfo=UTC),
        impressions=impressions,
        saves=saves,
    )


def test_optimizer_requires_minimum_sample_and_uses_smoothed_rates() -> None:
    optimizer = GrowthOptimizer(
        GrowthOptimizationPolicy(minimum_pins=2, minimum_impressions=100, exploration_fraction=0)
    )
    candidates = [candidate("a", "board-a"), candidate("b", "board-b")]
    history = [
        snapshot("1", "board-a", 100, 50),
        snapshot("2", "board-a", 100, 50),
        snapshot("3", "board-b", 80, 0),
    ]

    result = optimizer.optimize(candidates, history, as_of=date(2026, 10, 2))

    assert [item.candidate.plan.artwork_id for item in result.ranked] == ["a", "b"]
    assert result.recommendations["board-a"].eligible is True
    assert result.recommendations["board-b"].eligible is False
    assert "smoothed" in result.recommendations["board-a"].explanation
    assert result.recommendations["board-a"].smoothed_save_rate == pytest.approx(
        (100 + (100 / 280) * 500) / 700
    )


def test_optimizer_deduplicates_overlaps_ignores_stale_data_and_keeps_rights_unchanged() -> None:
    optimizer = GrowthOptimizer(GrowthOptimizationPolicy(minimum_pins=1, minimum_impressions=1))
    item = candidate("a", "board-a")
    duplicate_overlap = snapshot("1", "board-a", 1000, 1000, days_ago=2)
    stale = snapshot("2", "board-a", 1000, 0, days_ago=45)

    first = optimizer.optimize(
        [item],
        [snapshot("1", "board-a", 100, 10), duplicate_overlap, stale],
        as_of=date(2026, 10, 2),
    )
    second = optimizer.optimize(
        [item],
        [stale, duplicate_overlap, snapshot("1", "board-a", 100, 10)],
        as_of=date(2026, 10, 2),
    )

    assert first == second
    assert first.recommendations["board-a"].pin_count == 1
    assert first.ranked[0].candidate.plan.rights_status == "public_domain"
    assert first.ranked[0].candidate.plan.publishable is False


def test_exploration_allocation_is_spread_at_configured_fraction() -> None:
    optimizer = GrowthOptimizer(GrowthOptimizationPolicy(exploration_fraction=0.2))
    proven = candidate("proven", "board-a", 0.9)
    unknown = candidate("unknown", "board-new", 0.4)
    history = [snapshot("pin-1", "board-a", 100, 90)]

    results = [
        optimizer.optimize(
            [proven, unknown], history, as_of=date(2026, 10, 2), allocation_index=index
        )
        for index in range(5)
    ]

    assert [result.exploration_opportunity for result in results] == [
        False,
        False,
        False,
        False,
        True,
    ]
    assert results[0].ranked[0].candidate.plan.artwork_id == "proven"
    assert results[4].ranked[0].candidate.plan.artwork_id == "unknown"
    assert results[4].ranked[0].priority < 0
    assert results[4].ranked[0].exploration is True


def test_exploration_falls_back_to_least_sampled_board_when_all_are_proven() -> None:
    optimizer = GrowthOptimizer(
        GrowthOptimizationPolicy(minimum_pins=1, minimum_impressions=1, exploration_fraction=0.2)
    )
    candidates = [candidate("popular", "board-popular"), candidate("rare", "board-rare")]
    history = [
        snapshot("p1", "board-popular", 1000, 100),
        snapshot("r1", "board-rare", 100, 10),
    ]

    result = optimizer.optimize(candidates, history, as_of=date(2026, 10, 2), allocation_index=4)

    assert result.ranked[0].candidate.plan.artwork_id == "rare"
    assert result.ranked[0].priority == -1
    assert result.ranked[0].exploration is True


@pytest.mark.parametrize("allocation_index", [-1, 1.5, True])
def test_allocation_index_must_be_non_negative_integer(allocation_index: int) -> None:
    optimizer = GrowthOptimizer()

    with pytest.raises(ValueError, match="allocation_index"):
        optimizer.optimize([], [], as_of=date(2026, 10, 2), allocation_index=allocation_index)


def test_old_overlapping_interval_is_excluded_when_it_starts_before_recency_cutoff() -> None:
    optimizer = GrowthOptimizer(GrowthOptimizationPolicy(minimum_pins=1, minimum_impressions=1))
    crossing = PinMetricSnapshot(
        pin_id="pin-crossing",
        artwork_id="met:crossing",
        board_id="board-a",
        interval_start=date(2026, 9, 1),
        interval_end=date(2026, 10, 1),
        observed_at=datetime(2026, 10, 2, tzinfo=UTC),
        impressions=100,
        saves=50,
    )

    result = optimizer.optimize([candidate("a", "board-a")], [crossing], as_of=date(2026, 10, 2))

    assert result.baseline_save_rate is None
    assert result.recommendations == {}


def test_zero_data_is_neutral_and_exploration_is_deterministic() -> None:
    optimizer = GrowthOptimizer(GrowthOptimizationPolicy(exploration_fraction=0.2))
    candidates = [candidate("b", "unknown", 0.6), candidate("a", "unknown", 0.6)]

    result = optimizer.optimize(candidates, [], as_of=date(2026, 10, 2), allocation_index=4)

    assert [item.candidate.plan.artwork_id for item in result.ranked] == ["a", "b"]
    assert all(item.adjustment == 0 for item in result.ranked)
    assert all(item.exploration for item in result.ranked)


def test_exploration_fraction_does_not_dampen_normal_engagement_adjustment() -> None:
    history = [snapshot("1", "board-a", 100, 80), snapshot("2", "board-a", 100, 80)]
    candidate_item = candidate("a", "board-a")
    with_exploration = GrowthOptimizer(
        GrowthOptimizationPolicy(minimum_pins=2, minimum_impressions=100, exploration_fraction=0.2)
    ).optimize([candidate_item], history, as_of=date(2026, 10, 2))
    full_exploitation = GrowthOptimizer(
        GrowthOptimizationPolicy(minimum_pins=2, minimum_impressions=100, exploration_fraction=0)
    ).optimize([candidate_item], history, as_of=date(2026, 10, 2))

    assert with_exploration.ranked[0].adjustment == pytest.approx(
        full_exploitation.ranked[0].adjustment
    )
    assert with_exploration.ranked[0].exploration is False


def test_board_performance_aggregates_without_candidates() -> None:
    history = [
        snapshot("1", "board-a", 600, 30),
        snapshot("2", "board-a", 700, 40),
        snapshot("3", "board-a", 800, 50),
        snapshot("4", "board-b", 100, 10),
    ]
    policy = GrowthOptimizationPolicy(minimum_pins=3, minimum_impressions=500)

    report = board_performance(history, as_of=date(2026, 10, 2), policy=policy)

    assert report.snapshot_count == 4
    assert report.baseline_save_rate == pytest.approx(130 / 2200)
    board_a = report.recommendations["board-a"]
    assert board_a.eligible is True
    assert board_a.pin_count == 3
    assert board_a.impressions == 2100
    assert board_a.observed_saves == 120
    assert board_a.smoothed_save_rate is not None
    board_b = report.recommendations["board-b"]
    assert board_b.eligible is False
    assert board_b.smoothed_save_rate is None


def test_board_performance_ignores_untracked_and_overlapping_history() -> None:
    first = snapshot("1", "board-a", 600, 30)
    overlapping = first.model_copy(update={"observed_at": first.observed_at + timedelta(hours=1)})
    untracked = snapshot("2", "", 100, 5).model_copy(update={"board_id": None})

    report = board_performance(
        [first, overlapping, untracked],
        as_of=date(2026, 10, 2),
        policy=GrowthOptimizationPolicy(minimum_pins=1, minimum_impressions=1),
    )

    assert report.snapshot_count == 1
    assert list(report.recommendations) == ["board-a"]
    assert report.recommendations["board-a"].pin_count == 1
    assert report.recommendations["board-a"].impressions == 600
    assert report.recommendations["board-a"].observed_saves == 30
