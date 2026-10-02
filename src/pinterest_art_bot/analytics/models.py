"""Typed snapshots and provider boundary for Pinterest Pin metrics."""

from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class PinMetricSnapshot(BaseModel):
    """Metrics observed for one Pin over a provider-defined date interval.

    A missing provider metric remains ``None``; it is never coerced to zero.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    pin_id: str = Field(min_length=1)
    artwork_id: str = Field(min_length=1)
    board_id: str | None = None
    provenance: str = Field(default="unknown", min_length=1)
    interval_start: date
    interval_end: date
    observed_at: datetime
    impressions: int | None = Field(default=None, ge=0)
    saves: int | None = Field(default=None, ge=0)
    pin_clicks: int | None = Field(default=None, ge=0)
    outbound_clicks: int | None = Field(default=None, ge=0)

    @field_validator("observed_at")
    @classmethod
    def require_aware_observation(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        return value

    @model_validator(mode="after")
    def require_ordered_interval(self) -> PinMetricSnapshot:
        if self.interval_start > self.interval_end:
            raise ValueError("interval_start must be on or before interval_end")
        return self


class AnalyticsProvider(Protocol):
    """Read-only asynchronous boundary for fetching Pin metrics."""

    async def fetch(self, pin_id: str, start: date, end: date) -> PinMetricSnapshot:
        """Fetch metrics for one Pin and inclusive date interval."""
        ...
