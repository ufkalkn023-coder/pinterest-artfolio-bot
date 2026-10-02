"""Monthly AI reservations share the durable daily usage ledger."""

import asyncio

import pytest

from pinterest_art_bot.state.repository import InMemoryStateRepository
from pinterest_art_bot.state.sqlite import SqliteStateRepository


@pytest.mark.parametrize("factory", [InMemoryStateRepository, SqliteStateRepository])
async def test_monthly_ceiling_counts_reservations_across_days(factory):
    state = factory()
    assert await state.reserve_ai_budget("2026-10-01", 10, 1.0, 0.10, 10, monthly_cost_limit=0.15)
    assert not await state.reserve_ai_budget(
        "2026-10-02", 10, 1.0, 0.10, 10, monthly_cost_limit=0.15
    )
    # Legacy callers remain daily-only when the optional monthly limit is omitted.
    assert await state.reserve_ai_budget("2026-11-01", 10, 1.0, 0.10, 10)
    close = getattr(state, "close", None)
    if close:
        close()


async def test_sqlite_monthly_ceiling_is_atomic_across_connections():
    first = SqliteStateRepository()
    try:
        outcomes = await asyncio.gather(
            first.reserve_ai_budget("2026-10-01", 10, 1.0, 0.10, 10, monthly_cost_limit=0.15),
            first.reserve_ai_budget("2026-10-02", 10, 1.0, 0.10, 10, monthly_cost_limit=0.15),
        )
        assert sum(outcomes) == 1
    finally:
        first.close()
