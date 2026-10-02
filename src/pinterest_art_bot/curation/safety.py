"""Cheap conservative source-text rejection, never a visual safety approval."""

from __future__ import annotations

import re

from pinterest_art_bot.domain.artwork import Artwork

_RESTRICTED = re.compile(
    r"\b(?:nudes?|nudity|naked|erotic|pornography|sexual|graphic violence)\b", re.IGNORECASE
)


def source_safety_risk(artwork: Artwork) -> str | None:
    text = " ".join([artwork.title, artwork.description or "", *artwork.tags])
    return "source_content_risk" if _RESTRICTED.search(text) else None
