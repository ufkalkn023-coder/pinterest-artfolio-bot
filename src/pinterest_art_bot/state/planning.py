"""Atomic daily plan admission rules shared by storage implementations."""

from __future__ import annotations

from typing import Any

from pinterest_art_bot.media.hashing import is_degenerate


def plan_fits(
    plans: list[dict[str, Any]],
    data: dict[str, Any],
    daily_limit: int,
    board_limit: int,
    artist_limit: int,
) -> bool:
    candidate = data["plan"]
    phash = data.get("image_perceptual_hash")
    if len(plans) >= daily_limit:
        return False
    for saved in plans:
        prior = saved["plan"]
        if (
            prior["artwork_id"] == candidate["artwork_id"]
            or (prior["image_sha256"] == candidate["image_sha256"])
            or saved["scheduled_at"] == data["scheduled_at"]
            or (
                phash is not None
                and not is_degenerate(phash)
                and (saved.get("image_perceptual_hash") or "").lower() == phash.lower()
            )
        ):
            return False
    boards = sum(1 for saved in plans if saved["plan"]["board_key"] == candidate["board_key"])
    artists = sum(1 for saved in plans if saved["artist_key"] == data["artist_key"])
    return boards < board_limit and artists < artist_limit
