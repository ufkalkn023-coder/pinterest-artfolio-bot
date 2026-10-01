"""Cross-connection publication guards under deterministic interleavings."""

import asyncio
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest

from pinterest_art_bot.domain.publication import PublicationRecord, PublicationState
from pinterest_art_bot.state.sqlite import SqliteStateRepository


class _PausedConnection:
    """Pause once after a real publication SELECT has materialized its rows."""

    def __init__(self, connection, selected, resume, fetch_method):
        self._connection = connection
        self._selected = selected
        self._resume = resume
        self._fetch_method = fetch_method
        self._paused = False

    def execute(self, sql, parameters=()):
        cursor = self._connection.execute(sql, parameters)
        if not self._paused and sql.lstrip().startswith("SELECT") and "FROM publications" in sql:
            self._paused = True
            return _PausedCursor(cursor, self._selected, self._resume, self._fetch_method)
        return cursor

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, *args):
        return self._connection.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self._connection, name)


class _PausedCursor:
    def __init__(self, cursor, selected, resume, fetch_method):
        self._cursor = cursor
        self._selected = selected
        self._resume = resume
        self._fetch_method = fetch_method

    def __getattr__(self, name):
        method = getattr(self._cursor, name)
        if name != self._fetch_method:
            return method

        def fetch():
            rows = method()
            self._selected.set()
            assert self._resume.wait(5), "test did not release its paused SELECT"
            return rows

        return fetch


async def test_reservation_holds_write_lock_from_state_check_through_insert(tmp_path):
    path = tmp_path / "state.db"
    reserver = SqliteStateRepository(path)
    publisher = SqliteStateRepository(path)
    selected = threading.Event()
    resume = threading.Event()
    await reserver.save_record(PublicationRecord(artwork_canonical_id="met:1"))
    publisher._conn.execute("PRAGMA busy_timeout=0")
    reserver._conn = _PausedConnection(reserver._conn, selected, resume, "fetchone")
    pending = asyncio.create_task(reserver.reserve_artwork("met:1", "contender"))
    try:
        assert await asyncio.to_thread(selected.wait, 5)
        published = PublicationRecord(
            artwork_canonical_id="met:1", state=PublicationState.PUBLISHED, pin_id="pin-1"
        )
        # No sleeps: a zero busy timeout reveals whether the state check already
        # owns the SQLite write transaction, before we permit the INSERT.
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await publisher.save_record(published)
        resume.set()
        assert await pending is True
        assert await publisher.artwork_was_published("met:1") is False
        assert await publisher.reserve_artwork("met:1", "another-run") is False
    finally:
        resume.set()
        await asyncio.gather(pending, return_exceptions=True)
        reserver.close()
        publisher.close()


async def test_stale_sweep_preserves_new_publication_and_counts_only_changed_rows(tmp_path):
    path = tmp_path / "state.db"
    sweeper = SqliteStateRepository(path)
    publisher = SqliteStateRepository(path)
    selected = threading.Event()
    resume = threading.Event()
    for artwork_id in ("met:finishing", "met:abandoned"):
        record = PublicationRecord(
            artwork_canonical_id=artwork_id, state=PublicationState.PUBLISHING
        )
        record.updated_at = datetime.now(UTC) - timedelta(hours=3)
        await sweeper.save_record(record)
    sweeper._conn = _PausedConnection(sweeper._conn, selected, resume, "fetchall")
    pending = asyncio.create_task(sweeper.sweep_stale_inflight_records(1800))
    try:
        assert await asyncio.to_thread(selected.wait, 5)
        record = await publisher.get_record("met:finishing")
        record.pin_id = "accepted-pin"
        record.transition_to(PublicationState.PUBLISHED)
        await publisher.save_record(record)
        resume.set()
        assert await pending == ["met:abandoned"]
        published = await publisher.get_record("met:finishing")
        assert published.state == PublicationState.PUBLISHED
        assert published.pin_id == "accepted-pin"
        assert await publisher.artwork_was_published("met:finishing") is True
        assert (await publisher.get_record("met:abandoned")).state == PublicationState.AMBIGUOUS
    finally:
        resume.set()
        await asyncio.gather(pending, return_exceptions=True)
        sweeper.close()
        publisher.close()
