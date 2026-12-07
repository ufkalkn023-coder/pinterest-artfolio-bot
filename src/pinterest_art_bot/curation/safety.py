"""Cheap conservative source-text rejection, never a visual safety approval."""

from __future__ import annotations

import re

from pinterest_art_bot.domain.artwork import Artwork

_RESTRICTED = re.compile(
    r"\b(?:nudes?|nudity|naked|erotic|pornography|sexual|graphic violence)\b", re.IGNORECASE
)

# Documented list of classical-art nudity subjects and non-English terms
# applied when PUBLISH_WITHOUT_AI_REVIEW=true and AI_CURATION_ENABLED=false.
# False rejections are acceptable; false approvals are not.
STRICT_SUBJECT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("venus", r"venus"),
    ("aphrodite", r"aphrodite"),
    ("bathsheba", r"bathsheba"),
    ("susanna", r"susanna"),
    ("danae", r"dana[eë]"),
    ("leda", r"leda"),
    ("odalisque", r"odalisques?"),
    ("bather", r"bathers?"),
    ("bathing", r"bathing"),
    ("three graces", r"three\s+graces"),
    ("nymph", r"nymphs?"),
    ("satyr", r"satyrs?"),
    ("bacchanal", r"bacchanal(?:s|ia)?"),
    ("toilette", r"toilette"),
    ("diana and actaeon", r"diana\s+and\s+actaeon"),
    ("andromeda", r"andromeda"),
    ("galatea", r"galatea"),
    ("adam and eve", r"adam\s+and\s+eve"),
    ("saint sebastian", r"(?:saint|st\.?)\s+sebastian"),
    ("academy study", r"academy\s+study"),
    ("figure study", r"figure\s+study"),
    ("the toilet of", r"the\s+toilet\s+of"),
    ("nu", r"nu"),
    ("baigneuse", r"baigneuses?"),
)

_STRICT_SUBJECT_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(rf"\b{pattern}\b", re.IGNORECASE))
    for label, pattern in STRICT_SUBJECT_PATTERNS
)


def source_safety_risk(artwork: Artwork, *, strict: bool = False) -> str | None:
    """Return a conservative source-text risk reason, or None if no match.

    When ``strict=False`` (default, AI-enabled path), checks title, description,
    and tags against explicit restricted terms only and returns
    ``"source_content_risk"``.

    When ``strict=True`` (opt-in non-AI publishing mode), also checks
    ``artwork.classification`` and ``STRICT_SUBJECT_PATTERNS`` with word
    boundaries, returning ``"source_content_risk (<matched_term>)"``.
    """
    if not strict:
        text = " ".join([artwork.title, artwork.description or "", *artwork.tags])
        return "source_content_risk" if _RESTRICTED.search(text) else None

    text = " ".join(
        [
            artwork.title,
            artwork.classification or "",
            artwork.description or "",
            *artwork.tags,
        ]
    )
    if match := _RESTRICTED.search(text):
        return f"source_content_risk ({match.group(0).lower()})"
    for label, pattern in _STRICT_SUBJECT_REGEXES:
        if pattern.search(text):
            return f"source_content_risk ({label})"
    return None
