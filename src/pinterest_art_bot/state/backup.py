"""SQLite-aware snapshots and restore to a new path; never overwrite live state."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from pinterest_art_bot.ai.ledger import AI_BUDGET_NAMESPACE


def backup_database(source: Path, destination: Path) -> None:
    """Snapshot committed SQLite/WAL content using SQLite's online backup API."""
    _copy_database(source, destination)


def restore_database(source: Path, destination: Path, *, environment: str) -> None:
    """Restore a checked snapshot to a new path while retaining environment identity."""
    if destination.exists():
        raise FileExistsError(destination)
    with sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True) as db:
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Backup integrity check failed")
        try:
            if environment == "ai-budget":
                row = db.execute(
                    "SELECT value FROM budget_metadata WHERE key='namespace'"
                ).fetchone()
                expected = AI_BUDGET_NAMESPACE
            else:
                row = db.execute("SELECT environment FROM state_environment WHERE id=1").fetchone()
                expected = environment
        except sqlite3.OperationalError as error:
            raise ValueError("Backup environment cannot be verified") from error
        if row != (expected,):
            raise ValueError("Backup environment does not match restore environment")
    _copy_database(source, destination)


def _copy_database(source: Path, destination: Path) -> None:
    if not source.is_file() or source.is_symlink():
        raise ValueError("Source must be an existing regular database file")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation makes concurrent invocations and existing destinations fail safely.
    with destination.open("xb"):
        pass
    try:
        with (
            sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True) as origin,
            sqlite3.connect(destination) as target,
        ):
            target.execute("PRAGMA synchronous=FULL")
            origin.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("Backup integrity check failed")
    except BaseException:
        destination.unlink()
        raise
