import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pinterest_art_bot.ai.ledger import SqliteAIBudgetLedger
from pinterest_art_bot.ai.models import ProviderResponse
from pinterest_art_bot.ai.provider import AITransientError
from pinterest_art_bot.ai.service import AnalysisService, AnalysisSkippedError
from pinterest_art_bot.bootstrap import build_application
from pinterest_art_bot.state.repository import InMemoryStateRepository
from pinterest_art_bot.state.sqlite import SqliteStateRepository
from tests.test_ai_analysis import FakeAI, config, request


async def test_distinct_services_share_monthly_reservation(tmp_path: Path):
    path = tmp_path / "shared-ai.db"
    first_ledger = SqliteAIBudgetLedger(path)
    second_ledger = SqliteAIBudgetLedger(path)
    settings = config().model_copy(
        update={"ai_daily_request_limit": 10, "ai_monthly_cost_limit_usd": 0.15}
    )
    first = AnalysisService(
        FakeAI(), InMemoryStateRepository(), settings, budget_ledger=first_ledger
    )
    second = AnalysisService(
        FakeAI(), InMemoryStateRepository(), settings, budget_ledger=second_ledger
    )

    outcomes = await asyncio.gather(
        first.analyze(request()),
        second.analyze(request().model_copy(update={"canonical_id": "another:1"})),
        return_exceptions=True,
    )
    assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, AnalysisSkippedError) for outcome in outcomes) == 1
    usage = await first_ledger.ai_usage(datetime.now(UTC).date().isoformat())
    assert usage["requests"] == 1
    assert usage["reserved_cost"] == pytest.approx(0.10)
    first_ledger.close()
    second_ledger.close()


async def test_shared_ledger_reservation_survives_restart(tmp_path: Path):
    path = tmp_path / "restart.db"
    ledger = SqliteAIBudgetLedger(path)
    assert await ledger.reserve_ai_budget("2026-10-01", 10, 1, 0.10, 10, monthly_cost_limit=0.15)
    ledger.close()
    restarted = SqliteAIBudgetLedger(path)
    try:
        assert not await restarted.reserve_ai_budget(
            "2026-10-02", 10, 1, 0.10, 10, monthly_cost_limit=0.15
        )
    finally:
        restarted.close()


async def test_retry_uses_a_second_shared_reservation_and_records_usage(tmp_path: Path):
    class TransientOnce(FakeAI):
        async def analyze(self, request):
            self.calls += 1
            if self.calls == 1:
                raise AITransientError("rate limited", input_tokens=4, output_tokens=1)
            return ProviderResponse(payload=json.dumps(self.data), input_tokens=10, output_tokens=8)

    ledger = SqliteAIBudgetLedger(tmp_path / "retry.db")
    try:
        settings = config().model_copy(
            update={
                "ai_daily_request_limit": 2,
                "ai_monthly_cost_limit_usd": 0.50,
                "ai_max_retries": 1,
            }
        )
        service = AnalysisService(
            TransientOnce(), InMemoryStateRepository(), settings, budget_ledger=ledger
        )
        await service.analyze(request())
        usage = await ledger.ai_usage(datetime.now(UTC).date().isoformat())
        assert usage["requests"] == 2
        assert usage["reserved_cost"] == pytest.approx(0.20)
        assert usage["input_tokens"] == 14
        assert usage["output_tokens"] == 9
    finally:
        ledger.close()


def test_foreign_application_database_is_refused_without_mutation(tmp_path: Path):
    path = tmp_path / "production.sqlite"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE publications (artwork_canonical_id TEXT PRIMARY KEY)")
    connection.close()
    with pytest.raises(ValueError, match="foreign"):
        SqliteAIBudgetLedger(path)
    connection = sqlite3.connect(path)
    tables = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    connection.close()
    assert tables == {"publications"}


@pytest.mark.parametrize("environment", ["production", "sandbox"])
def test_publication_database_is_never_adopted_as_ai_ledger(tmp_path: Path, environment: str):
    path = tmp_path / f"{environment}.sqlite"
    repository = SqliteStateRepository(path)
    repository.close()
    with pytest.raises(ValueError, match="foreign"):
        SqliteAIBudgetLedger(path)


def test_unmarked_and_hard_linked_files_are_refused(tmp_path: Path):
    unmarked = tmp_path / "unmarked.sqlite"
    sqlite3.connect(unmarked).close()
    with pytest.raises(ValueError, match=r"foreign|unmarked"):
        SqliteAIBudgetLedger(unmarked)

    source = tmp_path / "marked.db"
    ledger = SqliteAIBudgetLedger(source)
    ledger.close()
    hard_link = tmp_path / "linked.db"
    hard_link.hardlink_to(source)
    with pytest.raises(ValueError, match="single-link"):
        SqliteAIBudgetLedger(hard_link)


async def test_text_token_estimate_is_saved_without_becoming_reservation():
    state = InMemoryStateRepository()
    settings = config(
        ai_input_cost_per_million_usd=0.10,
        ai_output_cost_per_million_usd=0.50,
    )
    service = AnalysisService(FakeAI(), state, settings)
    await service.analyze(request())
    cached = await state.get_ai_analysis(service.cache_key(request()))
    assert cached["estimated_cost_usd"] == pytest.approx(0.000006)
    assert cached["usage_day"] == datetime.now(UTC).date().isoformat()

    no_rates = AnalysisService(FakeAI(), InMemoryStateRepository(), config())
    await no_rates.analyze(request())
    no_rates_cache = await no_rates.state.get_ai_analysis(no_rates.cache_key(request()))
    assert no_rates_cache["estimated_cost_usd"] is None


def test_bootstrap_refuses_symlinked_ai_budget_path(tmp_path: Path):
    source = tmp_path / "real-budget.db"
    ledger = SqliteAIBudgetLedger(source)
    ledger.close()
    linked = tmp_path / "linked-budget.db"
    linked.symlink_to(source)
    settings = config(ai_api_key="fake-contract-key", ai_budget_db_path=str(linked))
    with pytest.raises(ValueError, match="symlink"):
        build_application(settings, in_memory_state=True)
