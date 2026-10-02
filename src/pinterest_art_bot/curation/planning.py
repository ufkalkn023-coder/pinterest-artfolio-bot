"""Pure scheduling of ranked dry-run plans into daily publication slots."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pinterest_art_bot.media.hashing import is_degenerate
from pinterest_art_bot.pipeline.models import DryRunPlan


class PlanningPolicy(BaseModel):
    """Limits and spacing rules for one UTC day of planned Pins."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    daily_target: int = Field(default=24, ge=0, le=100)
    per_run_limit: int = Field(default=1, ge=0, le=100)
    candidate_pool_limit: int = Field(default=72, ge=1, le=100)
    max_per_board: int = Field(default=6, ge=1, le=100)
    max_per_artist: int = Field(default=2, ge=1, le=100)
    min_spacing_seconds: int = Field(default=3600, ge=1)


class RankedCandidate(BaseModel):
    """A dry-run plan with a curation score and diversity identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan: DryRunPlan
    score: float = Field(ge=0.0, le=1.0)
    artist_key: str = Field(min_length=1)
    growth_priority: int = 0
    growth_explanation: str | None = None
    image_perceptual_hash: str | None = None

    @field_validator("image_perceptual_hash")
    @classmethod
    def validate_perceptual_hash(cls, value: str | None) -> str | None:
        if value is not None and (
            len(value) != 16 or any(c not in "0123456789abcdefABCDEF" for c in value)
        ):
            raise ValueError("image_perceptual_hash must be 16 hexadecimal characters")
        return value.lower() if value is not None else None


class ScheduledPlan(BaseModel):
    """A dry-run plan assigned to a UTC publication opportunity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan: DryRunPlan
    scheduled_at: datetime
    score: float = Field(ge=0.0, le=1.0)
    image_perceptual_hash: str | None = None

    @field_validator("scheduled_at")
    @classmethod
    def require_aware_schedule(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("scheduled_at must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("image_perceptual_hash")
    @classmethod
    def validate_perceptual_hash(cls, value: str | None) -> str | None:
        if value is not None and (
            len(value) != 16 or any(c not in "0123456789abcdefABCDEF" for c in value)
        ):
            raise ValueError("image_perceptual_hash must be 16 hexadecimal characters")
        return value.lower() if value is not None else None


class DailyPlan(BaseModel):
    """Opportunities and selections for a single UTC calendar day."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    day: date
    opportunities: list[datetime]
    selected: list[ScheduledPlan]
    skipped: int = Field(ge=0)
    skipped_reasons: dict[str, int] = Field(default_factory=dict)


class DailyPlanner:
    """Build a deterministic daily schedule without performing I/O or writes."""

    def __init__(
        self,
        policy: PlanningPolicy | None = None,
        *,
        rank_for_slot: Callable[[list[RankedCandidate], datetime], list[RankedCandidate]]
        | None = None,
    ) -> None:
        self.policy = policy or PlanningPolicy()
        self._rank_for_slot = rank_for_slot

    def select(
        self,
        candidates: list[RankedCandidate],
        *,
        now: datetime,
        existing: list[ScheduledPlan] | None = None,
        include_current: bool = False,
        daily_write_limit: int = 24,
        published_today: int = 0,
        board_counts: dict[str, int] | None = None,
        artist_counts: dict[str, int] | None = None,
    ) -> DailyPlan:
        """Select bounded candidates for future slots on ``now``'s UTC day."""
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if daily_write_limit < 0 or published_today < 0:
            raise ValueError("daily_write_limit and published_today must be non-negative")

        now_utc = now.astimezone(UTC)
        day = now_utc.date()
        existing_today = [
            item for item in (existing or []) if item.scheduled_at.astimezone(UTC).date() == day
        ]
        opportunities = self._opportunities(day)
        same_day_count = len(existing_today) + published_today
        day_limit = min(self.policy.daily_target, daily_write_limit)
        remaining_day = max(day_limit - same_day_count, 0)

        slots: list[datetime] = []
        prior_times = sorted(item.scheduled_at.astimezone(UTC) for item in existing_today)
        for slot in opportunities:
            if slot < now_utc or (slot == now_utc and not include_current):
                continue
            if any(
                abs((slot - prior).total_seconds()) < self.policy.min_spacing_seconds
                for prior in prior_times
            ):
                continue
            if slots and (slot - slots[-1]).total_seconds() < self.policy.min_spacing_seconds:
                continue
            slots.append(slot)

        ranked_pool = sorted(
            candidates, key=lambda item: (item.growth_priority, -item.score, item.plan.artwork_id)
        )[: self.policy.candidate_pool_limit]
        skipped_reasons: dict[str, int] = {}

        def skip(reason: str) -> None:
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

        for _ in range(len(candidates) - len(ranked_pool)):
            skip("candidate_pool_limit")

        identities = {item.plan.artwork_id for item in existing_today}
        image_hashes = {item.plan.image_sha256.lower() for item in existing_today}
        perceptual_hashes = {
            item.image_perceptual_hash
            for item in existing_today
            if not is_degenerate(item.image_perceptual_hash)
        }
        board_use = dict(board_counts or {})
        artist_use = dict(artist_counts or {})
        for scheduled in existing_today:
            board_use[scheduled.plan.board_key] = board_use.get(scheduled.plan.board_key, 0) + 1

        selected: list[ScheduledPlan] = []
        pending = list(ranked_pool)
        while (
            pending
            and len(selected) < self.policy.per_run_limit
            and len(selected) < remaining_day
            and len(selected) < len(slots)
        ):
            eligible: list[RankedCandidate] = []
            for item in pending:
                if item.plan.artwork_id in identities:
                    skip("duplicate_artwork")
                elif item.plan.image_sha256.lower() in image_hashes or (
                    item.image_perceptual_hash is not None
                    and item.image_perceptual_hash in perceptual_hashes
                ):
                    skip("duplicate_image")
                elif board_use.get(item.plan.board_key, 0) >= self.policy.max_per_board:
                    skip("board_cap")
                elif artist_use.get(item.artist_key, 0) >= self.policy.max_per_artist:
                    skip("artist_cap")
                else:
                    eligible.append(item)
            pending = eligible
            if not pending:
                break
            if self._rank_for_slot is not None:
                reranked = self._rank_for_slot(pending, slots[len(selected)])
                prior = {item.plan.artwork_id: item for item in pending}
                if (
                    len(reranked) != len(pending)
                    or {item.plan.artwork_id for item in reranked} != set(prior)
                    or any(item.plan != prior[item.plan.artwork_id].plan for item in reranked)
                ):
                    raise ValueError("Slot ranking must preserve all candidate plans")
                pending = reranked
            candidate = min(
                pending,
                key=lambda item: (
                    item.growth_priority,
                    board_use.get(item.plan.board_key, 0),
                    artist_use.get(item.artist_key, 0),
                    -item.score,
                    item.plan.artwork_id,
                ),
            )
            pending.remove(candidate)
            selected.append(
                ScheduledPlan(
                    plan=candidate.plan,
                    scheduled_at=slots[len(selected)],
                    score=candidate.score,
                    image_perceptual_hash=candidate.image_perceptual_hash,
                )
            )
            identities.add(candidate.plan.artwork_id)
            image_hashes.add(candidate.plan.image_sha256.lower())
            if not is_degenerate(candidate.image_perceptual_hash):
                perceptual_hashes.add(candidate.image_perceptual_hash)
            board_use[candidate.plan.board_key] = board_use.get(candidate.plan.board_key, 0) + 1
            artist_use[candidate.artist_key] = artist_use.get(candidate.artist_key, 0) + 1

        # Candidates removed as infeasible are counted once; candidates left after the caps
        # or slot limits receive an explicit capacity reason.
        for _item in pending:
            skip("capacity")
        skipped = sum(skipped_reasons.values())
        return DailyPlan(
            day=day,
            opportunities=opportunities,
            selected=selected,
            skipped=skipped,
            skipped_reasons=skipped_reasons,
        )

    def _opportunities(self, day: date) -> list[datetime]:
        if self.policy.daily_target == 0:
            return []
        step = timedelta(seconds=86400 / self.policy.daily_target)
        midnight = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
        return [midnight + index * step for index in range(self.policy.daily_target)]
