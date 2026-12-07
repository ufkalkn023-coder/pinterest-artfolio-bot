"""Pure, deterministic recommendations from recent Pin engagement snapshots."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from math import floor

from pydantic import BaseModel, ConfigDict, Field

from pinterest_art_bot.analytics.models import PinMetricSnapshot
from pinterest_art_bot.curation.planning import RankedCandidate


class GrowthOptimizationPolicy(BaseModel):
    """Sampling, recency, smoothing, and exploration limits for growth guidance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    minimum_pins: int = Field(default=3, ge=1)
    minimum_impressions: int = Field(default=500, ge=1)
    smoothing_impressions: int = Field(default=500, ge=1)
    recency_days: int = Field(default=30, ge=1, le=365)
    exploration_fraction: float = Field(default=0.2, ge=0.0, le=1.0)


@dataclass(frozen=True)
class BoardGrowthRecommendation:
    board_id: str
    eligible: bool
    pin_count: int
    impressions: int
    observed_saves: int
    smoothed_save_rate: float | None
    baseline_save_rate: float | None
    explanation: str


@dataclass(frozen=True)
class GrowthRank:
    candidate: RankedCandidate
    score: float
    adjustment: float
    priority: int
    exploration: bool
    explanation: str


@dataclass(frozen=True)
class GrowthOptimization:
    ranked: tuple[GrowthRank, ...]
    recommendations: dict[str, BoardGrowthRecommendation]
    baseline_save_rate: float | None
    exploration_opportunity: bool


@dataclass(frozen=True)
class BoardPerformanceReport:
    """Board-level engagement summary for operators, independent of candidates.

    ``snapshot_count`` records the number of non-overlapping, recent,
    board-attributed snapshots with metrics included in the aggregation.
    """

    as_of: date
    policy: GrowthOptimizationPolicy
    snapshot_count: int
    baseline_save_rate: float | None
    recommendations: dict[str, BoardGrowthRecommendation]


def _non_overlapping_recent(
    snapshots: list[PinMetricSnapshot], as_of: date, recency_days: int
) -> list[PinMetricSnapshot]:
    cutoff = date.fromordinal(as_of.toordinal() - recency_days + 1)
    eligible = [
        item
        for item in snapshots
        if item.board_id is not None
        and item.interval_start >= cutoff
        and item.interval_end <= as_of
        and item.impressions is not None
        and item.saves is not None
    ]
    eligible.sort(
        key=lambda item: (
            item.pin_id,
            -item.observed_at.timestamp(),
            -item.interval_end.toordinal(),
            -item.interval_start.toordinal(),
            item.board_id or "",
            item.model_dump_json(),
        )
    )
    accepted: list[PinMetricSnapshot] = []
    intervals: dict[str, list[tuple[date, date]]] = defaultdict(list)
    for item in eligible:
        prior = intervals[item.pin_id]
        if any(item.interval_start <= end and start <= item.interval_end for start, end in prior):
            continue
        prior.append((item.interval_start, item.interval_end))
        accepted.append(item)
    return accepted


def _recommendations(
    recent: list[PinMetricSnapshot], policy: GrowthOptimizationPolicy
) -> tuple[dict[str, BoardGrowthRecommendation], float | None]:
    """Aggregate non-overlapping recent snapshots into per-board recommendations."""
    board_rows: dict[str, list[PinMetricSnapshot]] = defaultdict(list)
    for item in recent:
        if item.board_id is not None:
            board_rows[item.board_id].append(item)

    all_impressions = sum(item.impressions or 0 for item in recent)
    all_saves = sum(item.saves or 0 for item in recent)
    baseline = all_saves / all_impressions if all_impressions else None
    recommendations: dict[str, BoardGrowthRecommendation] = {}
    for board_id, rows in sorted(board_rows.items()):
        impressions = sum(item.impressions or 0 for item in rows)
        saves = sum(item.saves or 0 for item in rows)
        pin_count = len({item.pin_id for item in rows})
        enough_data = (
            baseline is not None
            and pin_count >= policy.minimum_pins
            and impressions >= policy.minimum_impressions
        )
        smoothed = (
            (saves + baseline * policy.smoothing_impressions)
            / (impressions + policy.smoothing_impressions)
            if enough_data and baseline is not None
            else None
        )
        explanation = (
            f"Eligible: {pin_count} Pins and {impressions} impressions; "
            f"smoothed save rate {smoothed:.4f} against baseline {baseline:.4f}."
            if smoothed is not None and baseline is not None
            else f"Insufficient sample: {pin_count}/{policy.minimum_pins} Pins, "
            f"{impressions}/{policy.minimum_impressions} impressions."
        )
        recommendations[board_id] = BoardGrowthRecommendation(
            board_id=board_id,
            eligible=enough_data,
            pin_count=pin_count,
            impressions=impressions,
            observed_saves=saves,
            smoothed_save_rate=smoothed,
            baseline_save_rate=baseline,
            explanation=explanation,
        )
    return recommendations, baseline


def board_performance(
    snapshots: list[PinMetricSnapshot],
    *,
    as_of: date,
    policy: GrowthOptimizationPolicy | None = None,
) -> BoardPerformanceReport:
    """Summarize board engagement without requiring planning candidates."""
    effective = policy or GrowthOptimizationPolicy()
    recent = _non_overlapping_recent(snapshots, as_of, effective.recency_days)
    recommendations, baseline = _recommendations(recent, effective)
    return BoardPerformanceReport(
        as_of=as_of,
        policy=effective,
        snapshot_count=len(recent),
        baseline_save_rate=baseline,
        recommendations=recommendations,
    )


class GrowthOptimizer:
    """Recommend proven board trends while keeping sparse history neutral."""

    def __init__(self, policy: GrowthOptimizationPolicy | None = None) -> None:
        self.policy = policy or GrowthOptimizationPolicy()

    def optimize(
        self,
        candidates: list[RankedCandidate],
        snapshots: list[PinMetricSnapshot],
        *,
        as_of: date,
        allocation_index: int = 0,
    ) -> GrowthOptimization:
        if (
            isinstance(allocation_index, bool)
            or not isinstance(allocation_index, int)
            or allocation_index < 0
        ):
            raise ValueError("allocation_index must be a non-negative integer")
        exploration_opportunity = floor(
            (allocation_index + 1) * self.policy.exploration_fraction
        ) > floor(allocation_index * self.policy.exploration_fraction)
        recent = _non_overlapping_recent(snapshots, as_of, self.policy.recency_days)
        recommendations, baseline = _recommendations(recent, self.policy)

        candidate_boards = {candidate.plan.board_id or "" for candidate in candidates}
        under_sampled = [
            board_id
            for board_id in candidate_boards
            if board_id not in recommendations or not recommendations[board_id].eligible
        ]
        under_sampled.sort(
            key=lambda board_id: (
                recommendations[board_id].impressions if board_id in recommendations else 0,
                recommendations[board_id].pin_count if board_id in recommendations else 0,
                board_id,
            )
        )
        exploration_priorities = {
            board_id: position - len(under_sampled)
            for position, board_id in enumerate(under_sampled)
        }

        # When every candidate's board has enough history, explore the least sampled board.
        if exploration_opportunity and not under_sampled:
            measured_candidates = {
                candidate.plan.board_id
                for candidate in candidates
                if candidate.plan.board_id in recommendations
            }
            if measured_candidates:
                least_sampled = min(
                    measured_candidates,
                    key=lambda board_id: (
                        recommendations[board_id].impressions,
                        recommendations[board_id].pin_count,
                        board_id,
                    ),
                )
                exploration_priorities[least_sampled] = -1

        ranked: list[GrowthRank] = []
        for candidate in candidates:
            candidate_board_id = candidate.plan.board_id
            lookup_board_id = candidate_board_id or ""
            recommendation = recommendations.get(lookup_board_id)
            adjustment = 0.0
            if (
                recommendation
                and recommendation.eligible
                and recommendation.smoothed_save_rate is not None
            ):
                assert baseline is not None
                adjustment = recommendation.smoothed_save_rate - baseline
            score = min(1.0, max(0.0, candidate.score + adjustment))
            priority = (
                exploration_priorities.get(lookup_board_id, 0) if exploration_opportunity else 0
            )
            exploration = priority < 0
            if exploration:
                explanation = (
                    f"Exploration opportunity: board {lookup_board_id or 'unknown'} is among the "
                    "least sampled candidates. "
                    f"Base score {candidate.score:.4f}; engagement adjustment {adjustment:+.4f}."
                )
            elif recommendation is None or not recommendation.eligible:
                explanation = (
                    f"Base score {candidate.score:.4f}; neutral because board history is absent "
                    "or below sampling thresholds."
                )
            else:
                explanation = (
                    f"Base score {candidate.score:.4f}; board engagement adjustment "
                    f"{adjustment:+.4f} after smoothing."
                )
            ranked.append(
                GrowthRank(
                    candidate=candidate,
                    score=score,
                    adjustment=adjustment,
                    priority=priority,
                    exploration=exploration,
                    explanation=explanation,
                )
            )
        ranked.sort(key=lambda item: (item.priority, -item.score, item.candidate.plan.artwork_id))
        return GrowthOptimization(
            ranked=tuple(ranked),
            recommendations=recommendations,
            baseline_save_rate=baseline,
            exploration_opportunity=exploration_opportunity,
        )


def rank_candidates(
    candidates: list[RankedCandidate],
    snapshots: list[PinMetricSnapshot],
    *,
    as_of: date,
    policy: GrowthOptimizationPolicy | None = None,
    allocation_index: int = 0,
) -> GrowthOptimization:
    """Callable integration boundary for the existing candidate ranking flow."""
    return GrowthOptimizer(policy).optimize(
        candidates, snapshots, as_of=as_of, allocation_index=allocation_index
    )
