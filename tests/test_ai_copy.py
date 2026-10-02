import pytest
from pydantic import ValidationError

from pinterest_art_bot.ai.models import ArtworkAnalysis
from pinterest_art_bot.domain.publication import BoardTarget
from pinterest_art_bot.pipeline.pin_composer import PinComposer
from pinterest_art_bot.rights.evaluator import RightsEvaluator
from tests.test_ai_analysis import analysis_data
from tests.test_pipeline_publish import monet


def test_selected_copy_cannot_add_invented_facts_and_always_discloses():
    artwork = monet()
    analysis = ArtworkAnalysis.model_validate(analysis_data(reason="invented provenance 2001"))
    copy = PinComposer().compose_analysis(
        artwork,
        analysis,
        RightsEvaluator().evaluate(artwork),
        BoardTarget(board_key="impressionism", board_name="Impressionism"),
    )
    assert "2001" not in copy.description
    assert "provenance" not in copy.description
    assert "License: Public domain" in copy.description
    assert len(copy.title) <= 100 and len(copy.description) <= 800
    assert copy.link == artwork.museum_object_url


@pytest.mark.parametrize("changes", [{"title": "a" * 101}, {"credit_line": "b" * 801}])
def test_overlength_copy_skips_instead_of_losing_identifying_facts(changes):
    artwork = monet(**changes)
    with pytest.raises(ValueError, match="limit"):
        PinComposer().compose_analysis(
            artwork,
            ArtworkAnalysis.model_validate(analysis_data()),
            RightsEvaluator().evaluate(artwork),
            BoardTarget(board_key="impressionism", board_name="Impressionism"),
        )


def test_copy_requires_unique_factual_fields():
    for fields in (["title", "museum_name", "title"], ["title", "museum_name", "provenance"]):
        with pytest.raises(ValidationError):
            ArtworkAnalysis.model_validate(analysis_data(description_fields=fields))
