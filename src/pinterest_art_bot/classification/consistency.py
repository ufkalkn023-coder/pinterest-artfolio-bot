"""Conservative consistency checks for museum movement evidence and dates."""

from __future__ import annotations

from pinterest_art_bot.classification.aliases import normalize_movement
from pinterest_art_bot.classification.artists import lookup_artist_movements
from pinterest_art_bot.domain.artwork import Artwork
from pinterest_art_bot.domain.movement import ArtMovement

_RENAISSANCE_FAMILY = {
    ArtMovement.EARLY_RENAISSANCE,
    ArtMovement.RENAISSANCE,
    ArtMovement.HIGH_RENAISSANCE,
    ArtMovement.NORTHERN_RENAISSANCE,
    ArtMovement.MANNERISM,
}
_IMPRESSIONISM_FAMILY = {
    ArtMovement.IMPRESSIONISM,
    ArtMovement.NEO_IMPRESSIONISM,
}

# Broad plausible creation-year intervals. A 100-year margin absorbs dating
# uncertainty; intervals are intentionally permissive and never classify alone.
_DATE_INTERVALS: dict[ArtMovement, tuple[int, int]] = {
    ArtMovement.ANCIENT: (-3500, 600),
    ArtMovement.MEDIEVAL: (400, 1600),
    ArtMovement.GOTHIC: (1100, 1600),
    ArtMovement.BYZANTINE: (300, 1500),
    ArtMovement.EARLY_RENAISSANCE: (1250, 1550),
    ArtMovement.RENAISSANCE: (1300, 1650),
    ArtMovement.HIGH_RENAISSANCE: (1450, 1600),
    ArtMovement.NORTHERN_RENAISSANCE: (1400, 1650),
    ArtMovement.MANNERISM: (1500, 1650),
    ArtMovement.BAROQUE: (1500, 1850),
    ArtMovement.ROCOCO: (1650, 1850),
    ArtMovement.NEOCLASSICISM: (1740, 1920),
    ArtMovement.ROMANTICISM: (1770, 1930),
    ArtMovement.REALISM: (1830, 1930),
    ArtMovement.IMPRESSIONISM: (1860, 1930),
    ArtMovement.POST_IMPRESSIONISM: (1880, 1940),
    ArtMovement.NEO_IMPRESSIONISM: (1880, 1940),
    ArtMovement.SYMBOLISM: (1870, 1940),
    ArtMovement.ART_NOUVEAU: (1880, 1930),
    ArtMovement.ARTS_AND_CRAFTS: (1860, 1930),
    ArtMovement.EXPRESSIONISM: (1890, 1960),
    ArtMovement.FAUVISM: (1900, 1930),
    ArtMovement.CUBISM: (1900, 1940),
    ArtMovement.FUTURISM: (1905, 1940),
    ArtMovement.CONSTRUCTIVISM: (1910, 1950),
    ArtMovement.DADA: (1910, 1940),
    ArtMovement.SURREALISM: (1920, 1970),
    ArtMovement.ART_DECO: (1910, 1940),
    ArtMovement.ABSTRACT_EXPRESSIONISM: (1940, 1970),
    ArtMovement.POP_ART: (1950, 1990),
    ArtMovement.MINIMALISM: (1950, 1990),
    ArtMovement.OP_ART: (1950, 1980),
    ArtMovement.MODERNISM: (1850, 2000),
    ArtMovement.CONTEMPORARY: (1940, 2100),
}


def _compatible(left: ArtMovement, right: ArtMovement) -> bool:
    if left == right:
        return True
    return any(
        left in family and right in family
        for family in (_RENAISSANCE_FAMILY, _IMPRESSIONISM_FAMILY)
    )


def classification_conflict(artwork: Artwork, movement: ArtMovement | None = None) -> str | None:
    """Return a deterministic conflict reason, if strong evidence disagrees."""
    if (
        artwork.year_start is not None
        and artwork.year_end is not None
        and artwork.year_start > artwork.year_end
    ):
        return f"Inverted creation date range: {artwork.year_start} > {artwork.year_end}."

    explicit = [
        normalized
        for raw in (artwork.movement_raw, artwork.style_raw, artwork.period_raw)
        if raw and (normalized := normalize_movement(raw)) is not None
    ]
    for index, first in enumerate(explicit):
        if any(not _compatible(first, other) for other in explicit[index + 1 :]):
            return "Conflicting explicit museum movement, style, or period metadata."
    if movement is not None and any(not _compatible(movement, item) for item in explicit):
        return "Proposed movement conflicts with explicit museum movement metadata."

    artist_movements = lookup_artist_movements(artwork.artist_name) if artwork.artist_name else None
    if explicit and artist_movements:
        explicit_movement = explicit[0]
        if explicit_movement not in artist_movements and not _compatible(
            explicit_movement, artist_movements[0]
        ):
            return "Explicit museum movement conflicts with the artist's primary movement."

    candidate = movement or (explicit[0] if explicit else None)
    if candidate in _DATE_INTERVALS and artwork.year_start is not None:
        earliest, latest = _DATE_INTERVALS[candidate]
        end = artwork.year_end if artwork.year_end is not None else artwork.year_start
        margin = 100
        if end < earliest - margin or artwork.year_start > latest + margin:
            return f"Creation date range conflicts with {candidate.value}."

    return None
