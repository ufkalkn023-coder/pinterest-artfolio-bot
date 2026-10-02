"""Immutable identity and publication snapshot shared with analytics consumers."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, field_validator

from pinterest_art_bot.domain.artwork import ArtworkIdentity
from pinterest_art_bot.domain.movement import MovementClassification
from pinterest_art_bot.domain.publication import BoardTarget, PublicationState


class SharedArtworkSnapshot(BaseModel):
    """Minimal stable artwork contract for planning and analytics boundaries."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: ArtworkIdentity
    image_sha256: str
    image_perceptual_hash: str | None = None
    classification: MovementClassification
    board: BoardTarget
    publication_state: PublicationState
    pin_id: str | None = None

    @field_validator("image_sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        if len(value) != 64 or any(
            character not in "0123456789abcdefABCDEF" for character in value
        ):
            raise ValueError("image_sha256 must be 64 hexadecimal characters")
        return value.lower()

    @field_validator("image_perceptual_hash")
    @classmethod
    def validate_perceptual_hash(cls, value: str | None) -> str | None:
        if value is not None and (
            len(value) != 16
            or any(character not in "0123456789abcdefABCDEF" for character in value)
        ):
            raise ValueError("image_perceptual_hash must be 16 hexadecimal characters")
        return value.lower() if value is not None else None
