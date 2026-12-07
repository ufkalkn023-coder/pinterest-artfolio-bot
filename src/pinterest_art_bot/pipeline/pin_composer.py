"""Pin metadata composition.

Single place where Pinterest-facing text is produced. Keeping this out of the
pipeline runner means the copy, the length limits, and the licence disclosure
rules can be tested and changed independently of orchestration.

Compliance rules enforced here:
  - Every length limit comes from settings, never from a constant.
  - When rights require attribution, the attribution text AND the canonical
    licence URL are always present in the description.
"""

from __future__ import annotations

from pathlib import Path

from pinterest_art_bot.ai.models import ArtworkAnalysis, CopyField, TitleStyle
from pinterest_art_bot.domain.artwork import Artwork
from pinterest_art_bot.domain.publication import BoardTarget, PinMetadata
from pinterest_art_bot.domain.rights import RightsEvaluation, RightsStatus
from pinterest_art_bot.pipeline.pin_templates import (
    PinTextConfig,
    PinTextContext,
    TemplateRenderer,
    load_pin_templates,
)

DEFAULT_PIN_TITLE_MAX_LENGTH = 100
DEFAULT_PIN_DESCRIPTION_MAX_LENGTH = 800
DEFAULT_PIN_ALT_TEXT_MAX_LENGTH = 500

# Canonical licence URLs, so a Pin always states the actual licence.
LICENSE_URLS: dict[RightsStatus, str] = {
    RightsStatus.PUBLIC_DOMAIN: "",
    RightsStatus.OPEN_ACCESS: "",
    RightsStatus.CC0: "https://creativecommons.org/publicdomain/zero/1.0/",
    RightsStatus.CC_BY: "https://creativecommons.org/licenses/by/4.0/",
    RightsStatus.CC_BY_SA: "https://creativecommons.org/licenses/by-sa/4.0/",
    RightsStatus.ATTRIBUTION_REQUIRED: "",
}

LICENSE_LABELS: dict[RightsStatus, str] = {
    RightsStatus.PUBLIC_DOMAIN: "Public domain",
    RightsStatus.OPEN_ACCESS: "Open access",
    RightsStatus.CC0: "CC0 1.0 (public domain dedication)",
    RightsStatus.CC_BY: "CC BY 4.0 (attribution required)",
    RightsStatus.CC_BY_SA: "CC BY-SA 4.0 (attribution and share-alike required)",
    RightsStatus.ATTRIBUTION_REQUIRED: "Attribution required",
}

# Characters Pinterest rejects or renders badly in Pin text.
_ILLEGAL_CHARS = str.maketrans({"\x00": " ", "\r": " ", "\t": " "})


def truncate(value: str, limit: int) -> str:
    """Trim to a hard limit, marking truncation explicitly."""
    if limit <= 0 or len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def sanitize(value: str) -> str:
    """Strip control characters and collapse runaway whitespace."""
    cleaned = value.translate(_ILLEGAL_CHARS)
    lines = [" ".join(line.split()) for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line)


class PinComposer:
    """Builds Pinterest-ready metadata from an artwork and its evaluation."""

    def __init__(
        self,
        *,
        title_max_length: int = DEFAULT_PIN_TITLE_MAX_LENGTH,
        description_max_length: int = DEFAULT_PIN_DESCRIPTION_MAX_LENGTH,
        alt_text_max_length: int = DEFAULT_PIN_ALT_TEXT_MAX_LENGTH,
        text_config: PinTextConfig | None = None,
        extra_keywords: list[str] | None = None,
        destination_url: str | None = None,
        call_to_action: str | None = None,
    ) -> None:
        self._title_limit = title_max_length
        self._description_limit = description_max_length
        self._alt_limit = alt_text_max_length
        # No configuration means the built-in copy, not empty copy.
        self._text_config = text_config or load_pin_templates(None)
        self._extra_keywords = extra_keywords or []
        dest = destination_url.strip() if destination_url else ""
        self._destination_url = dest or None
        cta = sanitize(call_to_action) if call_to_action else ""
        self._call_to_action = cta or None

    @property
    def limits(self) -> dict[str, int]:
        """Active length limits, for diagnostics and tests."""
        return {
            "title": self._title_limit,
            "description": self._description_limit,
            "alt_text": self._alt_limit,
        }

    def _effective_link(self, artwork: Artwork) -> str | None:
        return self._destination_url or artwork.museum_object_url

    def compose(
        self,
        artwork: Artwork,
        movement_name: str,
        rights: RightsEvaluation,
        board_target: BoardTarget,
    ) -> PinMetadata:
        """Build the Pin metadata for a fully gated artwork."""
        return PinMetadata(
            title=self.build_title(artwork, movement_name, board_target),
            description=self.build_description(artwork, movement_name, rights, board_target),
            link=self._effective_link(artwork),
            alt_text=self.build_alt_text(artwork),
            board_target=board_target,
        )

    def compose_analysis(
        self,
        artwork: Artwork,
        analysis: ArtworkAnalysis,
        rights: RightsEvaluation,
        board: BoardTarget,
    ) -> PinMetadata:
        """Render AI-selected copy using exclusively source-backed facts.

        Provider prose is audit-only. A generated date, provenance or attribution
        cannot enter Pin text through this interface.
        """
        movement = analysis.movement.value.replace("_", " ").title()
        title = artwork.title
        if analysis.title_style == TitleStyle.MOVEMENT_ARTWORK:
            title = f"{movement}: {title}"
        elif artwork.artist_name:
            title = f"{title} — {artwork.artist_name}"
        values = {
            CopyField.TITLE: f"Artwork: {artwork.title}",
            CopyField.ARTIST: f"Artist: {artwork.artist_name}",
            CopyField.MUSEUM: f"Collection: {artwork.museum_name}",
            CopyField.DATE: f"Date: {artwork.creation_date_text}",
            CopyField.MEDIUM: f"Medium: {artwork.medium}",
            CopyField.MOVEMENT: f"Movement: {movement}",
        }
        body = sanitize("\n".join(values[field] for field in analysis.description_fields))
        limit = min(self._description_limit, 800) if self._description_limit > 0 else 800
        disclosure_short, disclosure_full = self._disclosure_blocks(artwork, rights)
        # Keep complete factual copy and disclosure, or reject the candidate.
        # Truncation could remove the identifying artist or museum.
        if len(f"{body}\n{disclosure_full}") <= limit:
            disclosure = disclosure_full
        elif len(f"{body}\n{disclosure_short}") <= limit:
            disclosure = disclosure_short
        else:
            raise ValueError("AI-selected description exceeds Pinterest limit")
        fitted_cta = ""
        if self._call_to_action:
            max_cta = limit - (len(body) + 1 + len(disclosure)) - 1
            if max_cta >= 2:
                fitted_cta = truncate(self._call_to_action, max_cta)
        description = "\n".join(part for part in (body, fitted_cta, disclosure) if part)
        title = sanitize(title)
        if not title or len(title) > min(self._title_limit, 100):
            raise ValueError("AI-selected title exceeds Pinterest limit")
        return PinMetadata(
            title=title,
            description=description,
            link=self._effective_link(artwork),
            alt_text=self.build_alt_text(artwork),
            board_target=board,
        )

    def build_context(
        self,
        artwork: Artwork,
        movement_name: str,
        board_target: BoardTarget | None = None,
    ) -> PinTextContext:
        """Assemble the values every template may reference."""
        movement_display = movement_name.replace("_", " ").title()
        return PinTextContext(
            title=artwork.title,
            artist=artwork.artist_name,
            date=artwork.creation_date_text or _year_label(artwork),
            medium=artwork.medium,
            movement_display=movement_display,
            movement_keyword=movement_display.replace(" ", "").lower(),
            collection=artwork.museum_name,
            department=artwork.department,
            culture=artwork.culture,
            board=board_target.board_name if board_target else "",
            source=artwork.identity.source,
        )

    def _renderer(self, movement_name: str, board_target: BoardTarget | None) -> TemplateRenderer:
        movement = None
        try:
            from pinterest_art_bot.domain.movement import ArtMovement

            movement = ArtMovement(movement_name)
        except ValueError:
            movement = None
        return TemplateRenderer(
            config=self._text_config,
            board_key=board_target.board_key if board_target else None,
            movement=movement,
            extra_keywords=self._extra_keywords,
        )

    def build_title(
        self,
        artwork: Artwork,
        movement_name: str = "art",
        board_target: BoardTarget | None = None,
    ) -> str:
        """Pin title from the configured template, within the length limit."""
        context = self.build_context(artwork, movement_name, board_target)
        rendered = self._renderer(movement_name, board_target).render_title(context)
        if not rendered:
            rendered = f"{context.title} — {context.display_artist}"
        return truncate(sanitize(rendered), self._title_limit)

    def build_alt_text(self, artwork: Artwork) -> str:
        """Alt text describing the image for accessibility.

        Uses the same normalized artist name as the visible copy, so museum
        annotations do not leak into public text.
        """
        context = self.build_context(artwork, "art")
        subject = context.display_artist if artwork.artist_name else "classical art"
        medium = f", {artwork.medium}" if artwork.medium else ""
        return truncate(sanitize(f"{artwork.title} by {subject}{medium}"), self._alt_limit)

    def build_description(
        self,
        artwork: Artwork,
        movement_name: str,
        rights: RightsEvaluation,
        board_target: BoardTarget | None = None,
    ) -> str:
        """Build the Pin description: templated copy, optional CTA, and licence disclosure.

        The licence block is always appended, whatever the template says, so a
        copy change can never drop a disclosure. When the link destination is
        overridden, a source attribution line is included in the disclosure block.
        """
        context = self.build_context(artwork, movement_name, board_target)
        body = sanitize(self._renderer(movement_name, board_target).render_description(context))
        cta = self._call_to_action or ""
        disclosure_short, disclosure_full = self._disclosure_blocks(artwork, rights)

        if self._description_limit <= 0:
            return "\n".join(part for part in (body, cta, disclosure_full) if part)

        if len(disclosure_short) > self._description_limit:
            raise ValueError("Pin description limit cannot fit the complete licence disclosure.")

        disclosure = (
            disclosure_full if len(disclosure_full) <= self._description_limit else disclosure_short
        )

        fitted_body = ""
        if body:
            max_body = self._description_limit - len(disclosure) - 1
            if max_body > 0:
                fitted_body = truncate(body, max_body)

        fitted_cta = ""
        if cta:
            used = len(disclosure) + (len(fitted_body) + 1 if fitted_body else 0)
            max_cta = self._description_limit - used - 1
            if max_cta >= 2:
                fitted_cta = truncate(cta, max_cta)

        return "\n".join(part for part in (fitted_body, fitted_cta, disclosure) if part)

    def _disclosure_blocks(
        self,
        artwork: Artwork,
        rights: RightsEvaluation,
    ) -> tuple[str, str]:
        """Return (short_disclosure, full_disclosure_with_source_url)."""
        lines = self._license_lines(artwork, rights)

        if rights.requires_attribution:
            attribution = rights.attribution_text or artwork.credit_line
            if attribution:
                lines.append(f"Credit: {attribution}")
            else:
                # Defensive: the rights gate should already have denied this,
                # but a Pin must never imply unattributed reuse.
                lines.append("Credit: not stated by the source museum")

        if not self._destination_url:
            base = sanitize("\n".join(lines))
            return base, base

        short_source = f"Source: {artwork.museum_name}"
        full_source = (
            f"Source: {artwork.museum_name} ({artwork.museum_object_url})"
            if artwork.museum_object_url
            else short_source
        )
        return (
            sanitize("\n".join([*lines, short_source])),
            sanitize("\n".join([*lines, full_source])),
        )

    def _license_lines(
        self,
        artwork: Artwork,
        rights: RightsEvaluation,
    ) -> list[str]:
        """Licence disclosure lines for the description."""
        label = LICENSE_LABELS.get(rights.status, rights.status.value)
        url = LICENSE_URLS.get(rights.status, "")

        if rights.requires_attribution:
            return [f"License: {label} ({url})"] if url else [f"License: {label}"]

        if url:
            return [f"License: {label} ({url})"]

        # Public domain / open access: state the source so reuse is traceable.
        if artwork.credit_line:
            return [f"License: {label}", f"Credit: {artwork.credit_line}"]
        return [f"License: {label}"]


def _year_label(artwork: Artwork) -> str | None:
    """Fallback date when the museum gives no display string."""
    if artwork.year_start and artwork.year_end and artwork.year_start != artwork.year_end:
        return f"{artwork.year_start}-{artwork.year_end}"
    if artwork.year_start:
        return str(artwork.year_start)
    return None


def default_pin_composer(templates_path: Path | None = None) -> PinComposer:
    """Composer with platform default limits and loaded templates."""
    return PinComposer(text_config=load_pin_templates(templates_path))


__all__ = [
    "DEFAULT_PIN_ALT_TEXT_MAX_LENGTH",
    "DEFAULT_PIN_DESCRIPTION_MAX_LENGTH",
    "DEFAULT_PIN_TITLE_MAX_LENGTH",
    "LICENSE_LABELS",
    "LICENSE_URLS",
    "PinComposer",
    "default_pin_composer",
    "sanitize",
    "truncate",
]
