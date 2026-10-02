"""Shared, AI-only durable request and cost reservations."""

from __future__ import annotations

import asyncio
import math
import sqlite3
import stat
from datetime import date
from pathlib import Path
from typing import Any, Protocol

AI_BUDGET_NAMESPACE = "artfolio-ai-budget-v1"


class AIBudgetLedger(Protocol):
    async def reserve_ai_budget(
        self,
        day: str,
        request_limit: int,
        cost_limit: float,
        request_cost: float,
        max_requests: int,
        *,
        monthly_cost_limit: float | None = None,
    ) -> bool: ...

    async def record_ai_usage(
        self, day: str, input_tokens: int | None, output_tokens: int | None
    ) -> None: ...

    async def ai_usage(self, day: str) -> dict[str, Any]: ...


class SqliteAIBudgetLedger:
    """Atomic shared AI ledger, isolated from publication and museum state."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser().absolute()
        self._reject_symlink_components(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._reject_symlink_components(self.path)
        exists = self.path.exists()
        if exists:
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("AI budget database must be a regular, single-link file")
            if info.st_size == 0:
                raise ValueError("refusing unmarked AI budget database")

        self._conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        self._lock = asyncio.Lock()
        try:
            self._initialize_or_validate(existed=exists)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
        except sqlite3.DatabaseError as error:
            self._conn.close()
            raise ValueError("refusing invalid or foreign AI budget database") from error
        except Exception:
            self._conn.close()
            raise

    @staticmethod
    def _reject_symlink_components(path: Path) -> None:
        current = path
        while current != current.parent:
            if current.is_symlink():
                raise ValueError("AI budget database path cannot contain symlinks")
            current = current.parent

    def _initialize_or_validate(self, *, existed: bool) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            tables = {
                row[0]
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if not existed and not tables:
                self._conn.execute(
                    "CREATE TABLE budget_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                self._conn.execute(
                    "INSERT INTO budget_metadata(key,value) VALUES ('namespace',?)",
                    (AI_BUDGET_NAMESPACE,),
                )
                self._conn.execute(
                    "CREATE TABLE ai_usage ("
                    "day TEXT PRIMARY KEY, requests INTEGER NOT NULL, reserved_cost REAL NOT NULL, "
                    "input_tokens INTEGER NOT NULL DEFAULT 0, "
                    "output_tokens INTEGER NOT NULL DEFAULT 0, "
                    "usage_unknown INTEGER NOT NULL DEFAULT 0)"
                )
                self._conn.execute("COMMIT")
                return

            if tables != {"budget_metadata", "ai_usage"}:
                raise ValueError("refusing unmarked or foreign AI budget database")
            row = self._conn.execute(
                "SELECT value FROM budget_metadata WHERE key='namespace'"
            ).fetchone()
            columns = {column[1] for column in self._conn.execute("PRAGMA table_info(ai_usage)")}
            if (
                row is None
                or row[0] != AI_BUDGET_NAMESPACE
                or columns
                != {
                    "day",
                    "requests",
                    "reserved_cost",
                    "input_tokens",
                    "output_tokens",
                    "usage_unknown",
                }
            ):
                raise ValueError("refusing unmarked or foreign AI budget database")
            self._conn.execute("COMMIT")
        except Exception:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    async def reserve_ai_budget(
        self,
        day: str,
        request_limit: int,
        cost_limit: float,
        request_cost: float,
        max_requests: int,
        *,
        monthly_cost_limit: float | None = None,
    ) -> bool:
        _validate_day(day)
        if not math.isfinite(request_cost) or request_cost < 0:
            raise ValueError("request reserve must be finite and non-negative")
        async with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT OR IGNORE INTO ai_usage(day,requests,reserved_cost) VALUES (?,0,0)",
                    (day,),
                )
                row = self._conn.execute(
                    "SELECT requests,reserved_cost FROM ai_usage WHERE day=?", (day,)
                ).fetchone()
                month_reserved = 0.0
                if monthly_cost_limit is not None:
                    month_reserved = self._conn.execute(
                        "SELECT COALESCE(SUM(reserved_cost),0) FROM ai_usage "
                        "WHERE substr(day,1,7)=?",
                        (day[:7],),
                    ).fetchone()[0]
                allowed = (
                    row[0] < min(request_limit, max_requests)
                    and cost_limit > 0
                    and row[1] + request_cost <= cost_limit
                    and (
                        monthly_cost_limit is None
                        or (
                            monthly_cost_limit > 0
                            and month_reserved + request_cost <= monthly_cost_limit
                        )
                    )
                )
                if allowed:
                    self._conn.execute(
                        "UPDATE ai_usage SET requests=requests+1, "
                        "reserved_cost=reserved_cost+? WHERE day=?",
                        (request_cost, day),
                    )
                self._conn.execute("COMMIT")
                return allowed
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    async def record_ai_usage(
        self, day: str, input_tokens: int | None, output_tokens: int | None
    ) -> None:
        _validate_day(day)
        async with self._lock:
            self._conn.execute(
                "UPDATE ai_usage SET input_tokens=input_tokens+?, "
                "output_tokens=output_tokens+?, usage_unknown=MAX(usage_unknown,?) WHERE day=?",
                (
                    input_tokens or 0,
                    output_tokens or 0,
                    int(input_tokens is None or output_tokens is None),
                    day,
                ),
            )

    async def ai_usage(self, day: str) -> dict[str, Any]:
        _validate_day(day)
        async with self._lock:
            cursor = self._conn.execute("SELECT * FROM ai_usage WHERE day=?", (day,))
            row = cursor.fetchone()
            if row is None:
                return {}
            return dict(zip((column[0] for column in cursor.description), row, strict=True))

    def close(self) -> None:
        self._conn.close()


def _validate_day(day: str) -> None:
    if len(day) != 10 or day[4] != "-" or day[7] != "-":
        raise ValueError("day must use YYYY-MM-DD format")
    try:
        date.fromisoformat(day)
    except ValueError as error:
        raise ValueError("day must use YYYY-MM-DD format") from error
