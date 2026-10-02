import sqlite3
from datetime import UTC, datetime

import pytest

from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.domain.publication import PublicationRecord, PublicationState
from pinterest_art_bot.state.backup import backup_database, restore_database
from pinterest_art_bot.state.factory import create_state_repository


async def test_backup_restore_retains_history_ambiguity_cache_metrics_and_attempts(tmp_path):
    source = tmp_path / "source.db"
    s = Settings(_env_file=None, state_db_path=str(source))
    repo = create_state_repository(s)
    ambiguous = PublicationRecord(
        artwork_canonical_id="cleveland:1", state=PublicationState.AMBIGUOUS
    )
    await repo.save_record(ambiguous)
    await repo.save_ai_analysis("cache", {"analysis": {"example": True}})
    await repo.save_metric_snapshot("metrics", {"artwork_id": "cleveland:1", "saves": None})
    now = datetime.now(UTC)
    assert await repo.reserve_pin_attempt(now, 1, 3600)
    backup = tmp_path / "backup.db"
    # Backup while WAL connection remains open: copied state must include WAL content.
    backup_database(source, backup)
    repo.close()
    restored = tmp_path / "restored.db"
    restore_database(backup, restored, environment="production")
    repo = create_state_repository(Settings(_env_file=None, state_db_path=str(restored)))
    assert (await repo.get_record("cleveland:1")).state == PublicationState.AMBIGUOUS
    assert await repo.get_ai_analysis("cache") == {"analysis": {"example": True}}
    assert (await repo.metric_snapshots("cleveland:1"))[0]["saves"] is None
    assert not await repo.reserve_pin_attempt(now, 1, 3600)
    repo.close()


def test_backup_restore_refuses_overwrites_and_environment_crossing(tmp_path):
    source = tmp_path / "source.db"
    repo = create_state_repository(Settings(_env_file=None, state_db_path=str(source)))
    repo.close()
    backup = tmp_path / "backup.db"
    backup_database(source, backup)
    with pytest.raises(FileExistsError):
        backup_database(source, backup)
    with pytest.raises(ValueError, match="environment"):
        restore_database(backup, tmp_path / "sandbox.db", environment="sandbox")
    with pytest.raises(FileExistsError):
        restore_database(backup, source, environment="production")
    assert not (tmp_path / "sandbox.db").exists()


def test_corrupt_backup_never_leaves_destination(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not sqlite")
    with pytest.raises(sqlite3.DatabaseError):
        restore_database(bad, tmp_path / "restored.db", environment="production")
    assert not (tmp_path / "restored.db").exists()


async def test_budget_backup_restore_preserves_monthly_reservations(tmp_path):
    from pinterest_art_bot.ai.ledger import SqliteAIBudgetLedger

    ledger = SqliteAIBudgetLedger(tmp_path / "budget.db")
    assert await ledger.reserve_ai_budget("2026-10-01", 10, 1, 0.1, 10, monthly_cost_limit=0.15)
    backup_database(ledger.path, tmp_path / "budget-backup.db")
    ledger.close()
    restore_database(
        tmp_path / "budget-backup.db", tmp_path / "budget-restored.db", environment="ai-budget"
    )
    ledger = SqliteAIBudgetLedger(tmp_path / "budget-restored.db")
    assert not await ledger.reserve_ai_budget("2026-10-02", 10, 1, 0.1, 10, monthly_cost_limit=0.15)
    ledger.close()


def test_publication_database_refuses_ai_budget_path(tmp_path):
    from pinterest_art_bot.ai.ledger import SqliteAIBudgetLedger

    ledger = SqliteAIBudgetLedger(tmp_path / "budget.db")
    ledger.close()
    with pytest.raises(ValueError, match="environment"):
        create_state_repository(Settings(_env_file=None, state_db_path=str(tmp_path / "budget.db")))
