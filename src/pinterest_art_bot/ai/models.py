"""Schemas for untrusted provider output and narrow source-backed input."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pinterest_art_bot.domain.artwork import Artwork
from pinterest_art_bot.domain.movement import ArtMovement

ANALYSIS_VERSION = "artfolio-analysis-v1-safety-v1"


class SourceField(StrEnum):
    TITLE = "title"
    ARTIST = "artist_name"
    MUSEUM = "museum_name"
    DATE = "creation_date_text"
    MEDIUM = "medium"
    STYLE = "style_raw"
    PERIOD = "period_raw"
    MOVEMENT = "movement_raw"
    TAGS = "tags"
    CULTURE = "culture"
    OBJECT_TYPE = "object_type"


class SafetyVerdict(StrEnum):
    SAFE = "safe"
    UNCERTAIN = "uncertain"
    BLOCKED = "blocked"


class TitleStyle(StrEnum):
    ARTWORK_ARTIST = "artwork_artist"
    MOVEMENT_ARTWORK = "movement_artwork"


class CopyField(StrEnum):
    TITLE = "title"
    ARTIST = "artist_name"
    MUSEUM = "museum_name"
    DATE = "creation_date_text"
    MEDIUM = "medium"
    MOVEMENT = "movement"


class ArtworkAnalysis(BaseModel):
    """AI selects source-backed facts; arbitrary generated factual prose is never published."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )
    movement: ArtMovement
    confidence: float = Field(ge=0, le=1, strict=True)
    evidence_fields: list[SourceField] = Field(min_length=1, max_length=6)
    reason: str = Field(min_length=1, max_length=300)
    board_key: str = Field(min_length=1, max_length=80)
    suitability: float = Field(ge=0, le=1, strict=True)
    safety: SafetyVerdict
    safety_confidence: float = Field(ge=0, le=1, strict=True)
    safety_reason: str = Field(min_length=1, max_length=200)
    visual_review: bool = Field(strict=True)
    metadata_consistent: bool = Field(strict=True)
    title_style: TitleStyle
    description_fields: list[CopyField] = Field(min_length=3, max_length=6)

    @field_validator("description_fields")
    @classmethod
    def required_copy(cls, fields: list[CopyField]) -> list[CopyField]:
        if len(set(fields)) != len(fields) or not {
            CopyField.TITLE,
            CopyField.MUSEUM,
            CopyField.MOVEMENT,
        }.issubset(fields):
            raise ValueError("Copy needs unique artwork, museum and supported movement fields")
        return fields


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    canonical_id: str
    metadata: dict[str, str | int | list[str] | None]
    image_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    image_bytes: bytes = Field(repr=False, exclude=True)
    content_type: str
    board_movements: dict[str, list[str]] = Field(default_factory=dict)

    @classmethod
    def from_artwork(
        cls, artwork: Artwork, *, image_sha256: str, image_bytes: bytes, content_type: str
    ) -> AnalysisRequest:
        fields = [field.value for field in SourceField] + ["year_start", "year_end"]
        metadata: dict[str, str | int | list[str] | None] = {}
        for name in fields:
            value = getattr(artwork, name)
            if isinstance(value, str):
                value = value[:2000]
            elif isinstance(value, list):
                value = [str(item)[:100] for item in value[:20]]
            metadata[name] = value
        return cls(
            canonical_id=artwork.canonical_id,
            metadata=metadata,
            image_sha256=image_sha256,
            image_bytes=image_bytes,
            content_type=content_type,
        )


class ProviderResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    payload: str = Field(min_length=1, max_length=20000)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
