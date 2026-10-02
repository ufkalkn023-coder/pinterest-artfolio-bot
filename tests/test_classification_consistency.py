from pinterest_art_bot.classification.classifier import MovementClassifier
from pinterest_art_bot.classification.consistency import classification_conflict
from pinterest_art_bot.domain.artwork import Artwork, ArtworkIdentity
from pinterest_art_bot.domain.movement import ArtMovement, ConfidenceLevel


def artwork(**changes) -> Artwork:
    values = {
        "identity": ArtworkIdentity(source="test", source_object_id="1"),
        "title": "Test work",
        "museum_name": "Test Museum",
    }
    values.update(changes)
    return Artwork(**values)


def test_explicit_movement_conflict_is_reported():
    work = artwork(movement_raw="Baroque", style_raw="Impressionism")
    assert classification_conflict(work) is not None


def test_compatible_movement_family_is_not_a_conflict():
    work = artwork(movement_raw="Renaissance", style_raw="High Renaissance")
    assert classification_conflict(work) is None


def test_artist_secondary_membership_can_support_explicit_movement():
    work = artwork(artist_name="Claude Monet", movement_raw="Neo-Impressionism")
    assert classification_conflict(work) is None


def test_artist_primary_conflict_with_explicit_movement_is_reported():
    work = artwork(artist_name="Claude Monet", movement_raw="Baroque")
    assert classification_conflict(work) is not None


def test_proposed_movement_cannot_replace_conflicting_explicit_museum_movement():
    work = artwork(movement_raw="Dada", year_start=1925, year_end=1925)
    assert classification_conflict(work, ArtMovement.SURREALISM) is not None


def test_post_impressionism_is_not_compatible_with_impressionism():
    work = artwork(movement_raw="Impressionism", year_start=1890, year_end=1890)
    assert classification_conflict(work, ArtMovement.POST_IMPRESSIONISM) is not None


def test_date_conflict_holds_classification_and_preserves_evidence():
    work = artwork(movement_raw="Baroque", year_start=1200, year_end=1250)
    result = MovementClassifier().classify(work)
    assert result.primary_movement == ArtMovement.UNCLASSIFIED
    assert result.confidence_level == ConfidenceLevel.NONE
    assert result.evidence
    assert "date" in (result.reason or "").lower()


def test_inverted_dates_are_conflict():
    work = artwork(year_start=1700, year_end=1600)
    assert classification_conflict(work) is not None


def test_date_only_evidence_does_not_raise_confidence_above_low():
    result = MovementClassifier().classify(artwork(year_start=1750))
    assert result.primary_movement != ArtMovement.UNCLASSIFIED
    assert result.confidence_level in {ConfidenceLevel.LOW, ConfidenceLevel.NONE}
    assert not result.is_auto_publishable


def test_repeated_tags_cannot_accumulate_into_high_confidence():
    result = MovementClassifier().classify(artwork(tags=["Baroque"] * 3))
    assert result.primary_movement == ArtMovement.BAROQUE
    assert result.confidence_level != ConfidenceLevel.HIGH
    assert len(result.evidence) == 1


def test_classification_field_and_tag_cannot_accumulate_into_high_confidence():
    result = MovementClassifier().classify(artwork(classification="Baroque", tags=["Baroque"]))
    assert result.primary_movement == ArtMovement.BAROQUE
    assert result.confidence_level != ConfidenceLevel.HIGH
