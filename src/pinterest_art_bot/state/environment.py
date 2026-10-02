"""Durable environment binding for SQLite state, including copied backup files."""

from __future__ import annotations

import sqlite3
from pathlib import Path


def bind_state_environment(path: Path, environment: str) -> None:
    """Legacy databases belong to production; unlabelled Sandbox reuse is denied."""
    if str(path) == ":memory:":
        return
    if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
        raise ValueError("State path cannot be a symlink or hardlink")
    existed = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget_metadata'"
        ).fetchone():
            raise ValueError("AI budget database cannot be used as a publication environment")
        has_label = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_environment'"
        ).fetchone()
        if has_label:
            row = connection.execute(
                "SELECT environment FROM state_environment WHERE id=1"
            ).fetchone()
            if row is None or row[0] != environment:
                raise ValueError("State database environment does not match execution environment")
        else:
            if existed and environment == "sandbox":
                raise ValueError("Existing database has no verified Sandbox environment label")
            connection.execute(
                "CREATE TABLE state_environment (id INTEGER PRIMARY KEY CHECK(id=1), "
                "environment TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO state_environment VALUES (1,?)", (environment,))
