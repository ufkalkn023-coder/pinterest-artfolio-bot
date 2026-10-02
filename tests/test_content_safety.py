import pytest

from pinterest_art_bot.curation.safety import source_safety_risk
from tests.test_pipeline_publish import monet


@pytest.mark.parametrize("title", ["Study of a nude", "Erotic scene", "Graphic violence"])
def test_explicit_source_risk_is_conservatively_skipped(title):
    assert source_safety_risk(monet(title=title)) == "source_content_risk"


def test_safe_title_does_not_claim_visual_safety():
    assert source_safety_risk(monet()) is None
