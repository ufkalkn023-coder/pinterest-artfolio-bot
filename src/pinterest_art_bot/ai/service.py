"""Validated analysis, source reconciliation, caching and fail-closed budgets."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime

from pydantic import ValidationError

from pinterest_art_bot.ai.budget import estimate_text_token_cost_usd
from pinterest_art_bot.ai.ledger import AIBudgetLedger
from pinterest_art_bot.ai.models import (
    ANALYSIS_VERSION,
    AnalysisRequest,
    ArtworkAnalysis,
    CopyField,
    SafetyVerdict,
    SourceField,
)
from pinterest_art_bot.ai.provider import AITransientError, AnalysisProvider
from pinterest_art_bot.boards.config import BoardsConfiguration, default_boards_config
from pinterest_art_bot.classification.aliases import normalize_movement
from pinterest_art_bot.classification.artists import lookup_artist_movements
from pinterest_art_bot.classification.consistency import classification_conflict
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.domain.artwork import Artwork, ArtworkIdentity
from pinterest_art_bot.domain.movement import ArtMovement
from pinterest_art_bot.state.repository import StateRepository


class AnalysisSkippedError(RuntimeError):
    """Non-sensitive operational reason; candidate skipped without a write."""


class AnalysisService:
    def __init__(
        self,
        provider: AnalysisProvider,
        state: StateRepository,
        settings: Settings,
        boards: BoardsConfiguration | None = None,
        *,
        budget_ledger: AIBudgetLedger | None = None,
    ) -> None:
        self.provider = provider
        self.state = state
        self.settings = settings
        self.budget = budget_ledger or state
        self.boards = boards or default_boards_config()
        # Serialise cache check + request reservation, including identical images.
        self._lock = asyncio.Lock()

    def cache_key(self, request: AnalysisRequest) -> str:
        policy = [
            self.settings.movement_confidence_auto_threshold,
            self.settings.ai_safety_confidence_threshold,
            self.settings.ai_suitability_threshold,
        ]
        content = [
            ANALYSIS_VERSION,
            self.provider.cache_namespace,
            request.model_dump(exclude={"image_bytes"}),
            policy,
        ]
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()

    async def analyze(self, request: AnalysisRequest) -> ArtworkAnalysis:
        async with self._lock:
            if (
                not request.image_bytes
                or len(request.image_bytes) > self.settings.ai_max_image_bytes
            ):
                raise AnalysisSkippedError("image budget or missing image")
            key = self.cache_key(request)
            cached = await self.state.get_ai_analysis(key)
            if cached is not None:
                try:
                    analysis = ArtworkAnalysis.model_validate(cached["analysis"])
                    self.validate(analysis, request)
                    return analysis
                except (ValidationError, KeyError, TypeError) as error:
                    raise AnalysisSkippedError("invalid cached response") from error
            response = None
            response_day = ""
            last_error: Exception | None = None
            retry_limit = self.settings.ai_max_retries
            for attempt in range(retry_limit + 1):
                day = datetime.now(UTC).date().isoformat()
                reserved = await self.budget.reserve_ai_budget(
                    day,
                    self.settings.ai_daily_request_limit,
                    self.settings.ai_daily_cost_limit_usd,
                    self.settings.ai_max_request_cost_usd,
                    self.settings.ai_daily_request_limit,
                    monthly_cost_limit=self.settings.ai_monthly_cost_limit_usd,
                )
                if not reserved:
                    raise AnalysisSkippedError("AI daily or monthly budget exhausted")
                try:
                    response = await asyncio.wait_for(
                        self.provider.analyze(request), timeout=self.settings.ai_timeout_seconds
                    )
                    await self.budget.record_ai_usage(
                        day, response.input_tokens, response.output_tokens
                    )
                    response_day = day
                    break
                except asyncio.CancelledError:
                    # The remote request may have run, so keep its reservation spent.
                    await self.budget.record_ai_usage(day, None, None)
                    raise
                except Exception as error:
                    last_error = error
                    await self.budget.record_ai_usage(
                        day,
                        getattr(error, "input_tokens", None),
                        getattr(error, "output_tokens", None),
                    )
                    retryable = isinstance(error, (AITransientError, TimeoutError))
                    if not retryable or attempt >= retry_limit:
                        break
                    retry_after = getattr(error, "retry_after_seconds", None)
                    await asyncio.sleep(min(5.0, max(0.1, retry_after or 0.1)))
            if response is None:
                if isinstance(last_error, TimeoutError):
                    raise AnalysisSkippedError("AI timeout") from last_error
                raise AnalysisSkippedError("AI provider failure") from last_error
            try:
                analysis = ArtworkAnalysis.model_validate_json(response.payload)
            except (ValidationError, ValueError, TypeError, AttributeError) as error:
                raise AnalysisSkippedError("malformed AI response") from error
            # Cache validated safe AND rejected analyses: re-evaluation below enforces
            # current policy. Invalid/provider failures are not cached.
            await self.state.save_ai_analysis(
                key,
                {
                    "analysis": analysis.model_dump(mode="json"),
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "estimated_cost_usd": estimate_text_token_cost_usd(
                        response.input_tokens,
                        response.output_tokens,
                        input_cost_per_million_usd=self.settings.ai_input_cost_per_million_usd,
                        output_cost_per_million_usd=self.settings.ai_output_cost_per_million_usd,
                    ),
                    "usage_day": response_day,
                },
            )
            self.validate(analysis, request)
            return analysis

    def validate(self, analysis: ArtworkAnalysis, request: AnalysisRequest) -> None:
        if (
            analysis.safety != SafetyVerdict.SAFE
            or not analysis.visual_review
            or (analysis.safety_confidence < self.settings.ai_safety_confidence_threshold)
        ):
            raise AnalysisSkippedError("content safety uncertain or blocked")
        if not analysis.metadata_consistent:
            raise AnalysisSkippedError("metadata consistency conflict")
        if analysis.movement == ArtMovement.UNCLASSIFIED or (
            analysis.confidence < max(0.8, self.settings.movement_confidence_auto_threshold)
        ):
            raise AnalysisSkippedError("classification confidence below automatic threshold")
        if analysis.suitability < self.settings.ai_suitability_threshold:
            raise AnalysisSkippedError("Pinterest suitability below threshold")
        board = self.boards.get_board_by_key(analysis.board_key)
        if board is None or not board.enabled or analysis.movement not in board.movements:
            raise AnalysisSkippedError("invalid board recommendation")
        facts = request.metadata
        artifact = Artwork.model_validate(
            {"identity": ArtworkIdentity(source="analysis", source_object_id="input"), **facts}
        )
        if classification_conflict(artifact, analysis.movement):
            raise AnalysisSkippedError(
                "classification conflicts with source chronology or movement"
            )
        supported = False
        for field in analysis.evidence_fields:
            value = facts.get(field.value)
            if not value:
                raise AnalysisSkippedError("classification evidence missing from source")
            if field == SourceField.ARTIST and isinstance(value, str):
                supported |= analysis.movement in (lookup_artist_movements(value) or [])
            elif field in {
                SourceField.STYLE,
                SourceField.PERIOD,
                SourceField.MOVEMENT,
                SourceField.TAGS,
            }:
                values = value if isinstance(value, list) else [str(value)]
                supported |= any(normalize_movement(raw) == analysis.movement for raw in values)
        if not supported:
            raise AnalysisSkippedError("classification conflicts with supported source evidence")
        if facts.get("artist_name") and CopyField.ARTIST not in analysis.description_fields:
            raise AnalysisSkippedError("metadata consistency: known artist omitted")
        for copy_field in analysis.description_fields:
            if copy_field != CopyField.MOVEMENT and not facts.get(copy_field.value):
                raise AnalysisSkippedError("metadata consistency: copy field absent from source")
