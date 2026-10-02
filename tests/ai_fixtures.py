"""Explicit safe AI analysis fixture for tests that exercise publishing gates."""

from __future__ import annotations

from pinterest_art_bot.ai.models import (
    AnalysisRequest,
    ArtworkAnalysis,
    CopyField,
    ProviderResponse,
    SafetyVerdict,
    SourceField,
    TitleStyle,
)
from pinterest_art_bot.ai.service import AnalysisService
from pinterest_art_bot.boards.config import BoardsConfiguration
from pinterest_art_bot.classification.aliases import normalize_movement
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.domain.movement import ArtMovement
from pinterest_art_bot.state.repository import StateRepository


class _SafeAnalysisProvider:
    """Return schema-valid analysis only for movement evidence in source style fields."""

    cache_namespace = "tests:safe-analysis-fixture:v1"

    async def analyze(self, request: AnalysisRequest) -> ProviderResponse:
        evidence_fields = (SourceField.STYLE, SourceField.MOVEMENT)
        selected: tuple[ArtMovement, SourceField, str] | None = None
        for field in evidence_fields:
            raw = request.metadata.get(field.value)
            values = raw if isinstance(raw, list) else [raw]
            for value in values:
                if not isinstance(value, str) or not value.strip():
                    continue
                movement = normalize_movement(value)
                if movement is None:
                    continue
                board_key = next(
                    (
                        key
                        for key, movements in request.board_movements.items()
                        if movement.value in movements
                    ),
                    None,
                )
                if board_key is not None:
                    selected = (movement, field, board_key)
                    break
            if selected is not None:
                break

        if selected is None:
            movement, evidence, board_key = (
                ArtMovement.UNCLASSIFIED,
                SourceField.DATE,
                "impressionism",
            )
        else:
            movement, evidence, board_key = selected

        description_fields = [CopyField.TITLE, CopyField.MUSEUM, CopyField.MOVEMENT]
        if request.metadata.get("artist_name"):
            description_fields.append(CopyField.ARTIST)
        analysis = ArtworkAnalysis(
            movement=movement,
            confidence=0.99,
            evidence_fields=[evidence],
            reason="Test fixture uses source-backed movement evidence.",
            board_key=board_key,
            suitability=0.99,
            safety=SafetyVerdict.SAFE,
            safety_confidence=0.99,
            safety_reason="Explicit safe test fixture.",
            visual_review=True,
            metadata_consistent=True,
            title_style=TitleStyle.ARTWORK_ARTIST,
            description_fields=description_fields,
        )
        return ProviderResponse(payload=analysis.model_dump_json(), input_tokens=1, output_tokens=1)


def safe_analysis_service(
    settings: Settings,
    repo: StateRepository,
    boards: BoardsConfiguration | None = None,
) -> AnalysisService:
    """Build an explicit fake analysis service with ample test-only AI budgets."""
    ai_settings = settings.model_copy(
        update={
            "ai_daily_cost_limit_usd": 1000,
            "ai_daily_request_limit": 1000,
            "ai_max_request_cost_usd": 0.1,
            "ai_monthly_cost_limit_usd": 1000,
        }
    )
    return AnalysisService(_SafeAnalysisProvider(), repo, ai_settings, boards)
