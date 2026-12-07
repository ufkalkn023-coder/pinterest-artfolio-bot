"""Preflight must name AI configuration problems before a zero-yield run does."""

from __future__ import annotations

from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.pipeline.preflight import Check, CheckStatus, PreflightReport, _check_ai


def _checks(settings: Settings) -> dict[str, Check]:
    report = PreflightReport(museum="cleveland")
    _check_ai(report, settings)
    return {check.name: check for check in report.checks}


def _configured(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "ai_curation_enabled": True,
        "ai_api_key": "test-key",
        "ai_model": "test-model",
        "ai_daily_cost_limit_usd": 1.0,
        "ai_monthly_cost_limit_usd": 1.0,
        "ai_max_request_cost_usd": 0.1,
        "ai_input_cost_per_million_usd": 1.0,
        "ai_output_cost_per_million_usd": 1.0,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_disabled_ai_is_a_blocker_with_a_remedy() -> None:
    checks = _checks(Settings(_env_file=None))

    curation = checks["AI curation"]
    assert curation.status == CheckStatus.BLOCKER
    assert curation.remedy
    assert "AI provider" not in checks


def test_publish_without_ai_review_is_a_warning_when_ai_off() -> None:
    checks = _checks(Settings(_env_file=None, publish_without_ai_review=True))

    curation = checks["AI curation"]
    assert curation.status == CheckStatus.WARNING
    assert "text-only" in curation.detail
    assert "nudity" in curation.detail
    assert "PINTEREST_MAX_PINS_PER_DAY" in curation.remedy
    assert "AI provider" not in checks


def test_ai_on_path_ignores_publish_without_ai_review() -> None:
    checks = _checks(_configured(publish_without_ai_review=True))

    assert checks["AI curation"].status == CheckStatus.OK
    assert checks["AI provider"].status == CheckStatus.OK


def test_default_zero_budgets_are_blockers() -> None:
    settings = Settings(
        _env_file=None,
        ai_curation_enabled=True,
        ai_api_key="test-key",
        ai_model="test-model",
    )
    checks = _checks(settings)

    budget = checks["AI budget"]
    assert budget.status == CheckStatus.BLOCKER
    assert "AI_DAILY_COST_LIMIT_USD is 0" in budget.detail
    assert "AI_MONTHLY_COST_LIMIT_USD is 0" in budget.detail
    assert checks["AI cost accounting"].status == CheckStatus.WARNING


def test_missing_provider_fields_are_blockers() -> None:
    checks = _checks(
        Settings(
            _env_file=None,
            ai_curation_enabled=True,
            ai_api_key="",
            ai_model="",
        )
    )

    provider = checks["AI provider"]
    assert provider.status == CheckStatus.BLOCKER
    assert "AI_API_KEY is empty" in provider.detail
    assert "AI_MODEL is empty" in provider.detail


def test_non_https_endpoint_is_a_blocker() -> None:
    checks = _checks(_configured(ai_base_url="http://example.com/v1"))

    assert checks["AI provider"].status == CheckStatus.BLOCKER
    assert "HTTPS" in checks["AI provider"].detail


def test_malformed_endpoint_is_a_blocker() -> None:
    checks = _checks(_configured(ai_base_url="https://[::1"))

    assert checks["AI provider"].status == CheckStatus.BLOCKER
    assert "AI_BASE_URL" in checks["AI provider"].detail


def test_fully_configured_ai_has_no_blockers() -> None:
    checks = _checks(_configured())

    assert not [check for check in checks.values() if check.status == CheckStatus.BLOCKER]
    assert checks["AI provider"].status == CheckStatus.OK
    assert checks["AI budget"].status == CheckStatus.OK
    assert checks["AI cost accounting"].status == CheckStatus.OK
    assert checks["AI budget storage"].status == CheckStatus.OK


def test_budget_ledger_must_not_share_the_state_path(tmp_path) -> None:
    state = tmp_path / "state.db"
    checks = _checks(
        _configured(
            state_db_path=str(state),
            ai_budget_db_path=str(state),
        )
    )

    storage = checks["AI budget storage"]
    assert storage.status == CheckStatus.BLOCKER
    assert "collides" in storage.detail
