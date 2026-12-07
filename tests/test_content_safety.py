import pytest

from pinterest_art_bot.curation.safety import source_safety_risk
from tests.test_pipeline_publish import monet


@pytest.mark.parametrize("title", ["Study of a nude", "Erotic scene", "Graphic violence"])
def test_explicit_source_risk_is_conservatively_skipped(title):
    assert source_safety_risk(monet(title=title)) == "source_content_risk"


def test_safe_title_does_not_claim_visual_safety():
    assert source_safety_risk(monet()) is None


@pytest.mark.parametrize(
    ("field", "value", "expected_term"),
    [
        ("title", "The Birth of Venus", "venus"),
        ("title", "Aphrodite of Knidos", "aphrodite"),
        ("title", "Bathsheba at Her Bath", "bathsheba"),
        ("title", "Susanna and the Elders", "susanna"),
        ("title", "Danae", "danae"),
        ("title", "Danaë and the Shower of Gold", "danae"),
        ("title", "Leda and the Swan", "leda"),
        ("title", "Grande Odalisque", "odalisque"),
        ("title", "The Bathers", "bather"),
        ("title", "Bathing at Asnières", "bathing"),
        ("title", "The Three Graces", "three graces"),
        ("title", "Nymph and Satyr", "nymph"),
        ("title", "Dancing Satyrs", "satyr"),
        ("title", "A Bacchanal before a Herm", "bacchanal"),
        ("title", "La Toilette", "toilette"),
        ("title", "Diana and Actaeon", "diana and actaeon"),
        ("title", "Andromeda Chained to the Rocks", "andromeda"),
        ("title", "The Triumph of Galatea", "galatea"),
        ("title", "Adam and Eve", "adam and eve"),
        ("title", "Saint Sebastian", "saint sebastian"),
        ("title", "St. Sebastian", "saint sebastian"),
        ("classification", "Academy study", "academy study"),
        ("tags", ["Figure study"], "figure study"),
        ("description", "The toilet of Esther", "the toilet of"),
        ("title", "Nu couché", "nu"),
        ("title", "La Baigneuse", "baigneuse"),
        ("title", "Study of a nude", "nude"),
    ],
)
def test_strict_screen_rejects_classical_subjects_with_matched_term(field, value, expected_term):
    artwork = monet(**{field: value})
    reason = source_safety_risk(artwork, strict=True)
    assert reason is not None
    assert reason.startswith("source_content_risk")
    assert expected_term in reason


@pytest.mark.parametrize(
    "safe_text",
    [
        "The Nursery at Pontoise",
        "Annual Exhibition",
        "Menu Card",
        "Royal Academy of Arts",
        "Water Lilies in Giverny",
        "Satirical Print",
    ],
)
def test_strict_screen_respects_word_boundaries(safe_text):
    assert source_safety_risk(monet(title=safe_text), strict=True) is None


def test_default_non_strict_mode_is_unchanged_for_classical_titles():
    assert source_safety_risk(monet(title="The Birth of Venus")) is None
