"""Cost estimates for observed text-token usage; image-token costs need separate data."""

from __future__ import annotations


def estimate_text_token_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    input_cost_per_million_usd: float | None,
    output_cost_per_million_usd: float | None,
) -> float | None:
    """Estimate observed text-token cost when usage and both rates are configured.

    This is accounting guidance only. It is not used as a pre-request reserve because
    image tokenization and provider-specific pricing cannot be inferred here.
    """
    if (
        input_tokens is None
        or output_tokens is None
        or input_cost_per_million_usd is None
        or output_cost_per_million_usd is None
    ):
        return None
    return (
        input_tokens * input_cost_per_million_usd + output_tokens * output_cost_per_million_usd
    ) / 1_000_000
