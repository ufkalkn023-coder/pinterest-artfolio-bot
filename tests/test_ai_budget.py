import pytest

from pinterest_art_bot.ai.budget import estimate_text_token_cost_usd


def test_text_usage_estimate_uses_configured_rates_only():
    assert estimate_text_token_cost_usd(
        1_000_000,
        200_000,
        input_cost_per_million_usd=0.10,
        output_cost_per_million_usd=0.50,
    ) == pytest.approx(0.20)
    assert (
        estimate_text_token_cost_usd(
            None,
            20,
            input_cost_per_million_usd=0.10,
            output_cost_per_million_usd=0.50,
        )
        is None
    )
