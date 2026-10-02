"""Bounded ingestion of analytics for Pins in authoritative publication history."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any, Protocol

from pydantic import ValidationError

from pinterest_art_bot.analytics.models import PinMetricSnapshot
from pinterest_art_bot.state.repository import StateRepository


class PinAnalyticsClient(Protocol):
    """The read-only analytics operation supplied by the wired Pinterest client."""

    async def get_pin_analytics(self, pin_id: str, start: date, end: date) -> dict[str, Any]: ...


class AnalyticsIngestionReport:
    """Counts and partial-scan information for one bounded ingestion run."""

    def __init__(
        self,
        *,
        considered: int,
        saved: int,
        skipped_no_pin: int,
        skipped_malformed: int,
        failed: int,
        has_more: bool,
        unprocessed_records: int,
        next_cursor: tuple[str, str] | None,
    ) -> None:
        self.considered = considered
        self.saved = saved
        self.skipped_no_pin = skipped_no_pin
        self.skipped_malformed = skipped_malformed
        self.failed = failed
        self.has_more = has_more
        self.unprocessed_records = unprocessed_records
        self.next_cursor = next_cursor

    @property
    def partial(self) -> bool:
        return (
            self.has_more
            or self.failed > 0
            or self.skipped_malformed > 0
            or self.skipped_no_pin > 0
        )


def _summary_metrics(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract the endpoint's summary metric map from its dynamic response wrapper."""
    if not isinstance(payload, dict):
        raise ValueError("analytics response must be an object")
    direct_metrics = payload.get("summary_metrics")
    if isinstance(direct_metrics, dict):
        return {str(key): value for key, value in direct_metrics.items()}
    for key in sorted(payload):
        section = payload[key]
        if isinstance(section, dict) and isinstance(section.get("summary_metrics"), dict):
            section_metrics = section["summary_metrics"]
            return {str(metric): value for metric, value in section_metrics.items()}
    return {}


def _count_metric(metrics: dict[str, Any], *names: str) -> int | None:
    value: Any = None
    for name in names:
        if name in metrics:
            value = metrics[name]
            break
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("metric must be numeric")
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise ValueError("count metric must be a finite non-negative integer")
    if value < 0:
        raise ValueError("count metric must be a finite non-negative integer")
    return int(value)


class AnalyticsIngestor:
    """Fetch and replace deterministic metric snapshots for published Pins."""

    def __init__(
        self,
        client: PinAnalyticsClient,
        state: StateRepository,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._state = state
        self._clock = clock or (lambda: datetime.now(UTC))

    async def ingest(
        self,
        start: date,
        end: date,
        *,
        record_budget: int,
        cursor: tuple[str, str] | None = None,
    ) -> AnalyticsIngestionReport:
        if start > end:
            raise ValueError("analytics interval must be ordered")
        if (end - start).days > 89:
            raise ValueError("analytics interval must not exceed 90 inclusive dates")
        if record_budget < 1:
            raise ValueError("record_budget must be positive")

        records = await self._state.list_published_records(limit=record_budget + 1, before=cursor)
        has_more = len(records) > record_budget
        bounded_records = records[:record_budget]
        last = bounded_records[-1] if bounded_records else None
        effective_timestamp = (last.published_at or last.updated_at) if last else None
        next_cursor = (
            (effective_timestamp.astimezone(UTC).isoformat(), last.artwork_canonical_id)
            if last and effective_timestamp
            else cursor
        )
        report = AnalyticsIngestionReport(
            considered=len(bounded_records),
            saved=0,
            skipped_no_pin=0,
            skipped_malformed=0,
            failed=0,
            has_more=has_more,
            # Only budget+1 records are fetched, so this is a lower bound.
            unprocessed_records=max(1, len(records) - record_budget) if has_more else 0,
            next_cursor=next_cursor,
        )

        for record in bounded_records:
            if not record.pin_id:
                report.skipped_no_pin += 1
                continue
            try:
                payload = await self._client.get_pin_analytics(record.pin_id, start, end)
                metrics = _summary_metrics(payload)
                snapshot = PinMetricSnapshot(
                    pin_id=record.pin_id,
                    artwork_id=record.artwork_canonical_id,
                    board_id=record.board_target.board_id if record.board_target else None,
                    provenance="pinterest_pin_analytics",
                    interval_start=start,
                    interval_end=end,
                    observed_at=self._clock(),
                    impressions=_count_metric(metrics, "IMPRESSION", "impressions"),
                    saves=_count_metric(metrics, "SAVE", "saves"),
                    pin_clicks=_count_metric(metrics, "PIN_CLICK", "pin_clicks"),
                    outbound_clicks=_count_metric(metrics, "OUTBOUND_CLICK", "outbound_clicks"),
                )
            except (TypeError, ValueError, ValidationError):
                report.skipped_malformed += 1
                continue
            except Exception:
                # A failed Pin read is observable and does not block remaining budget.
                report.failed += 1
                continue

            key = f"pinterest:{snapshot.pin_id}:{start.isoformat()}:{end.isoformat()}"
            await self._state.save_metric_snapshot(key, snapshot.model_dump(mode="json"))
            report.saved += 1
        return report
