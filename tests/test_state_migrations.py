"""Schema versioning must upgrade old databases and refuse newer ones."""

import asyncio
import sqlite3

import pytest

from pinterest_art_bot.state.sqlite import SCHEMA_VERSION, SqliteStateRepository


def _legacy_database(path, version: int) -> None:
    """Create a pre-versioning database with data that must survive migration."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE cursors (name TEXT PRIMARY KEY, value INTEGER NOT NULL, "
        "updated_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO cursors VALUES ('discovery:met', 42, '2026-01-01T00:00:00+00:00')")
    conn.execute(f"PRAGMA user_version={version}")
    conn.commit()
    conn.close()


def _user_version(path) -> int:
    conn = sqlite3.connect(path)
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    conn.close()
    return version


def _table_exists(path, name: str) -> bool:
    conn = sqlite3.connect(path)
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    conn.close()
    return row is not None


def test_new_database_records_the_current_version(tmp_path):
    path = tmp_path / "state.db"
    SqliteStateRepository(path).close()

    assert _user_version(path) == SCHEMA_VERSION
    assert _table_exists(path, "text_cursors") is True


@pytest.mark.parametrize("version", [0, 1, 2])
def test_legacy_database_is_upgraded_without_data_loss(tmp_path, version):
    path = tmp_path / "state.db"
    _legacy_database(path, version)

    repo = SqliteStateRepository(path)
    assert _user_version(path) == SCHEMA_VERSION
    assert _table_exists(path, "text_cursors") is True
    assert asyncio.run(repo.get_cursor("discovery:met")) == 42
    repo.close()


def test_v2_database_gains_text_cursors(tmp_path):
    path = tmp_path / "state.db"
    _legacy_database(path, 2)
    assert _table_exists(path, "text_cursors") is False

    SqliteStateRepository(path).close()

    assert _table_exists(path, "text_cursors") is True
    assert _user_version(path) == SCHEMA_VERSION


def test_reopening_an_upgraded_database_is_idempotent(tmp_path):
    path = tmp_path / "state.db"
    _legacy_database(path, 1)

    first = SqliteStateRepository(path)
    first.close()
    second = SqliteStateRepository(path)
    assert asyncio.run(second.get_cursor("discovery:met")) == 42
    second.close()


def test_newer_database_is_refused(tmp_path):
    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="newer than this build"):
        SqliteStateRepository(path)
