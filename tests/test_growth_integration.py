from datetime import UTC, date, datetime

import pytest

from pinterest_art_bot.curation.planning import DailyPlanner, PlanningPolicy
from pinterest_art_bot.state.repository import InMemoryStateRepository
from pinterest_art_bot.state.sqlite import SqliteStateRepository
from tests.test_growth_optimizer import candidate


@pytest.mark.parametrize("sqlite", [False, True])
async def test_recent_metric_read_is_bounded_and_retains_missing_values(tmp_path, sqlite):
    repo = SqliteStateRepository(tmp_path / "metrics.db") if sqlite else InMemoryStateRepository()
    row = {
        "artwork_id": "cleveland:1",
        "interval_start": "2026-09-10",
        "interval_end": "2026-10-01",
        "observed_at": "2026-10-02T00:00:00+00:00",
        "saves": None,
    }
    await repo.save_metric_snapshot("new", row)
    await repo.save_metric_snapshot("old", row | {"interval_start": "2026-08-01"})
    await repo.save_metric_snapshot("future", row | {"interval_end": "2026-10-03"})
    rows = await repo.recent_metric_snapshots(date(2026, 9, 3), date(2026, 10, 2), limit=1)
    assert rows == [row]
    if sqlite:
        repo.close()


def test_exploration_priority_respected_after_hard_caps():
    a = candidate("proven", "board-a", 0.99)
    b = candidate("explore", "board-b", 0.1).model_copy(update={"growth_priority": -1})
    result = DailyPlanner(PlanningPolicy(per_run_limit=1)).select(
        [a, b], now=datetime(2026, 10, 2, tzinfo=UTC)
    )
    assert result.selected[0].plan.artwork_id == "explore"
    result = DailyPlanner(PlanningPolicy(per_run_limit=1, max_per_board=1)).select(
        [a, b], now=datetime(2026, 10, 2, tzinfo=UTC), board_counts={"explore": 1}
    )
    assert result.selected[0].plan.artwork_id == "proven"
    assert not a.plan.publishable and not b.plan.publishable


def test_slot_ranking_cannot_add_or_change_candidate_eligibility():
    blocked = candidate("blocked", "board-b")

    def unsafe_rank(pool, slot):
        return [
            blocked.model_copy(
                update={"plan": blocked.plan.model_copy(update={"publishable": True})}
            )
        ]

    planner = DailyPlanner(PlanningPolicy(per_run_limit=1), rank_for_slot=unsafe_rank)
    with pytest.raises(ValueError, match="preserve"):
        planner.select([blocked], now=datetime(2026, 10, 2, tzinfo=UTC))
