from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

import pinterest_art_bot.cli as cli
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.domain.publication import PublicationRecord, PublicationState
from pinterest_art_bot.state.repository import InMemoryStateRepository


class AnalyticsClient:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.response = response or {"all": {"summary_metrics": {"IMPRESSION": 5}}}
        self.calls: list[tuple[str, date, date]] = []

    async def get_pin_analytics(self, pin_id: str, start: date, end: date) -> dict[str, Any]:
        self.calls.append((pin_id, start, end))
        return self.response


class FailedAnalyticsClient(AnalyticsClient):
    async def get_pin_analytics(self, pin_id: str, start: date, end: date) -> dict[str, Any]:
        self.calls.append((pin_id, start, end))
        raise RuntimeError("simulated read failure")


class UsageLedger:
    async def ai_usage(self, day: str) -> dict[str, Any]:
        return {
            "day": day,
            "requests": 2,
            "reserved_cost": 0.03,
            "input_tokens": 1000,
            "output_tokens": 200,
        }


class App:
    def __init__(
        self,
        settings: Settings,
        *,
        client: AnalyticsClient | None,
        state_repo: InMemoryStateRepository | None = None,
        ai_budget_ledger: UsageLedger | None = None,
    ) -> None:
        self.settings = settings
        self.pinterest_client = client
        self.state_repo = state_repo or InMemoryStateRepository()
        self.ai_budget_ledger = ai_budget_ledger
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Settings:
    settings = Settings(
        _env_file=None,
        state_db_path=str(tmp_path / "state.db"),
        boards_config_path=str(tmp_path / "boards.yaml"),
        default_museum="artic",
        ai_model="test-model",
        ai_input_cost_per_million_usd=2.0,
        ai_output_cost_per_million_usd=4.0,
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    return settings


def test_analytics_ingest_passes_explicit_window_budget_cursor_and_sandbox(
    monkeypatch: pytest.MonkeyPatch, capsys, configured: Settings
) -> None:
    state = InMemoryStateRepository()
    import asyncio

    asyncio.run(
        state.save_record(
            PublicationRecord(
                artwork_canonical_id="met:42",
                state=PublicationState.PUBLISHED,
                pin_id="pin-42",
            )
        )
    )
    client = AnalyticsClient()
    app = App(configured, client=client, state_repo=state)
    called: list[App] = []

    def build_sandbox(settings: Settings) -> App:
        called.append(app)
        return app

    monkeypatch.setattr(cli, "build_sandbox_application", build_sandbox)

    result = cli.main(
        [
            "analytics-ingest",
            "--start",
            "2026-09-01",
            "--end",
            "2026-09-30",
            "--record-budget",
            "10",
            "--cursor",
            "2027-08-31T00:00:00Z",
            "met:41",
            "--sandbox",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert result == cli.EXIT_OK
    assert client.calls == [("pin-42", date(2026, 9, 1), date(2026, 9, 30))]
    assert payload["saved"] == 1
    assert payload["next_cursor"][1] == "met:42"
    assert called == [app]
    assert app.closed is True


def test_analytics_ingest_without_client_is_blocked_with_actionable_message(
    monkeypatch: pytest.MonkeyPatch, capsys, configured: Settings
) -> None:
    app = App(configured, client=None)
    monkeypatch.setattr(cli, "build_application", lambda settings: app)

    result = cli.main(
        ["analytics-ingest", "--start", "2026-09-01", "--end", "2026-09-30", "--record-budget", "1"]
    )

    assert result == cli.EXIT_BLOCKED
    assert "PINTEREST_ACCESS_TOKEN" in capsys.readouterr().err
    assert app.closed is True


def test_analytics_ingest_rejects_budget_over_limit_before_fetch(
    monkeypatch: pytest.MonkeyPatch, configured: Settings
) -> None:
    client = AnalyticsClient()
    app = App(configured, client=client)
    monkeypatch.setattr(cli, "build_application", lambda settings: app)

    with pytest.raises(SystemExit):
        cli.main(
            [
                "analytics-ingest",
                "--start",
                "2026-09-01",
                "--end",
                "2026-09-30",
                "--record-budget",
                "501",
            ]
        )

    assert client.calls == []


def test_analytics_ingest_partial_failure_returns_error(
    monkeypatch: pytest.MonkeyPatch, capsys, configured: Settings
) -> None:
    state = InMemoryStateRepository()
    import asyncio

    asyncio.run(
        state.save_record(
            PublicationRecord(
                artwork_canonical_id="met:failure",
                state=PublicationState.PUBLISHED,
                pin_id="pin-failure",
            )
        )
    )
    app = App(configured, client=FailedAnalyticsClient(), state_repo=state)
    monkeypatch.setattr(cli, "build_application", lambda settings: app)

    result = cli.main(
        [
            "analytics-ingest",
            "--start",
            "2026-09-01",
            "--end",
            "2026-09-30",
            "--record-budget",
            "1",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert result == cli.EXIT_ERROR
    assert payload["failed"] == 1
    assert payload["partial"] is True


def test_analytics_ingest_requires_bounded_arguments() -> None:
    parser = cli.create_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["analytics-ingest"])
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "analytics-ingest",
                "--start",
                "2026-09-01",
                "--end",
                "2026-09-30",
                "--record-budget",
                "501",
            ]
        )


def test_ai_usage_reports_configured_model_usage_and_labeled_text_estimate(
    monkeypatch: pytest.MonkeyPatch, capsys, configured: Settings
) -> None:
    app = App(configured, client=None, ai_budget_ledger=UsageLedger())
    monkeypatch.setattr(cli, "build_application", lambda settings: app)

    result = cli.main(["ai-usage", "--day", "2026-10-01"])

    payload = json.loads(capsys.readouterr().out)
    assert result == cli.EXIT_OK
    assert payload["day"] == "2026-10-01"
    assert payload["provider"] == "api.openai.com"
    assert payload["model"] == "test-model"
    assert payload["usage"]["requests"] == 2
    assert payload["estimated_text_token_cost_usd"] == pytest.approx(0.0028)
    assert "excludes image" in payload["estimate_scope"]
    assert "not provider invoice spend" in payload["usage_semantics"]
    assert app.closed is True


def test_ai_usage_without_ledger_returns_empty_usage(
    monkeypatch: pytest.MonkeyPatch, capsys, configured: Settings
) -> None:
    app = App(configured, client=None)
    monkeypatch.setattr(cli, "build_application", lambda settings: app)

    assert cli.main(["ai-usage"]) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["usage"] == {}
    assert payload["estimated_text_token_cost_usd"] is None
    assert payload["day"] == datetime.now(UTC).date().isoformat()
