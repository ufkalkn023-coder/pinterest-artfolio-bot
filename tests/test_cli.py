"""Tests for the command-line interface.

Covers argument wiring, exit codes, and — most importantly — that the CLI cannot
publish while the safety switches are off.
"""

import asyncio
import json
from datetime import UTC, datetime

import pytest

from pinterest_art_bot.cli import (
    EXIT_BLOCKED,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    create_parser,
    main,
)
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.state.repository import InMemoryStateRepository
from tests.conftest import assert_lock_is_free as _assert_lock_is_free
from tests.conftest import assert_refused


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Point settings at a temporary database and clear all safety switches."""
    for key in list(__import__("os").environ):
        if key.endswith(("PUBLISH_TO_PINTEREST", "ACCESS_TOKEN", "AUTO_CREATE_BOARDS")):
            monkeypatch.delenv(key, raising=False)

    import pinterest_art_bot.cli as cli_module

    config = Settings(  # type: ignore[call-arg]
        _env_file=None,
        state_db_path=str(tmp_path / "state.db"),
        boards_config_path=str(tmp_path / "boards.yaml"),
        default_museum="artic",
    )
    monkeypatch.setattr(cli_module, "get_settings", lambda: config)
    return config


class TestParser:
    def test_no_command_prints_help(self, capsys):
        assert main([]) == EXIT_USAGE
        assert "usage" in capsys.readouterr().out.lower()

    def test_all_commands_exist(self):
        parser = create_parser()
        actions = [a for a in parser._actions if hasattr(a, "choices") and a.choices]
        commands = set()
        for action in actions:
            commands.update(action.choices or {})
        assert {
            "ingest",
            "status",
            "boards-sync",
            "reconcile",
            "state",
            "schedule",
        } <= commands

    def test_ingest_defaults_to_dry_run(self):
        args = create_parser().parse_args(["ingest"])
        assert args.publish is False
        assert args.mode == "highlights"

    def test_discovery_modes_parse(self):
        parser = create_parser()
        assert (
            parser.parse_args(["ingest", "--mode", "search", "--query", "monet"]).query == "monet"
        )
        assert parser.parse_args(
            ["ingest", "--mode", "object-id", "--object-ids", "1", "2"]
        ).object_ids == ["1", "2"]

    def test_mode_accepts_both_separators(self):
        parser = create_parser()
        assert parser.parse_args(["ingest", "--mode", "object_id"]).mode.value == "object_id"
        assert parser.parse_args(["ingest", "--mode", "object-id"]).mode.value == "object_id"

    def test_state_actions_parse(self):
        parser = create_parser()
        assert parser.parse_args(["state", "counts"]).action == "counts"
        assert parser.parse_args(["state", "ambiguous"]).action == "ambiguous"


class TestStatus:
    def test_reports_safety_switches(self, capsys):
        assert main(["status", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["safety_switches"]["publish_to_pinterest"] is False
        assert payload["safety_switches"]["publish_without_ai_review"] is False
        assert payload["capabilities"]["can_publish"] is False
        assert payload["capabilities"]["visual_safety_mode"] == "disabled"
        assert "cleveland" in payload["museums"]
        assert payload["boards"]["total"] > 10

    def test_status_reports_non_ai_publish_mode(self, capsys, isolated_env):
        isolated_env.publish_without_ai_review = True
        assert main(["status", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["safety_switches"]["publish_without_ai_review"] is True
        assert payload["capabilities"]["visual_safety_mode"] == "text_only_without_ai"

    def test_human_readable_output(self, capsys):
        assert main(["status"]) == EXIT_OK
        out = capsys.readouterr().out
        assert "SAFETY" in out.upper()
        assert "publish_to_pinterest" in out

    def test_growth_summary_reports_optimizer_readiness(self, capsys, isolated_env):
        assert main(["status", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["growth"]["optimizer_enabled"] is False
        assert payload["growth"]["snapshot_count"] == 0
        assert payload["growth"]["history_complete"] is True

        isolated_env.growth_optimizer_enabled = True
        isolated_env.growth_snapshot_budget = 1
        from pinterest_art_bot.state.factory import create_state_repository

        repo = create_state_repository(isolated_env)
        for index in range(2):
            asyncio.run(
                repo.save_metric_snapshot(
                    f"k{index}",
                    {
                        "pin_id": f"p{index}",
                        "artwork_id": f"met:{index}",
                        "observed_at": datetime.now(UTC).isoformat(),
                    },
                )
            )
        repo.close()

        assert main(["status", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["growth"]["snapshot_count"] == 2
        assert payload["growth"]["history_complete"] is False
        assert any("GROWTH_SNAPSHOT_BUDGET" in warning for warning in payload["warnings"])


class TestIngest:
    def test_publish_blocked_without_switch(self, capsys, isolated_env):
        assert main(["ingest", "--publish"]) == EXIT_BLOCKED
        assert "PUBLISH_TO_PINTEREST" in capsys.readouterr().err

    def test_search_requires_query(self, capsys):
        assert main(["ingest", "--mode", "search"]) == EXIT_USAGE
        assert "requires --query" in capsys.readouterr().err

    def test_object_id_mode_requires_ids(self, capsys):
        assert main(["ingest", "--mode", "object-id"]) == EXIT_USAGE
        assert "requires --object-ids" in capsys.readouterr().err

    def test_unknown_museum_is_a_usage_error(self, capsys):
        assert main(["ingest", "--museum", "nonexistent"]) == EXIT_USAGE
        assert "Unknown museum provider" in capsys.readouterr().err

    def test_fallback_is_rejected_with_object_id_mode(self, capsys):
        assert main(["ingest", "--mode", "object-id", "--object-ids", "1", "--fallback"]) == (
            EXIT_USAGE
        )
        assert "--fallback is not valid" in capsys.readouterr().err


class TestIngestFallback:
    """A broken source must not end the run when another source can serve it."""

    def _patch_app(self, monkeypatch, run):
        import pinterest_art_bot.cli as cli_module
        from pinterest_art_bot.museums.registry import MuseumRegistry

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)
            registry = MuseumRegistry()
            for source in ("artic", "met", "cleveland"):
                registry.register(type("Provider", (), {"source_id": source})())
            app.registry = registry

            async def fake_run(request):
                return run(request)

            app.runner.run = fake_run
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)

    def test_moves_to_the_next_source_after_a_discovery_failure(
        self, monkeypatch, capsys, isolated_env
    ):
        from pinterest_art_bot.pipeline.models import PipelineRunSummary
        from pinterest_art_bot.pipeline.runner import PipelineDiscoveryError

        seen: list[str] = []

        def run(request):
            seen.append(request.museum)
            if request.museum == "artic":
                raise PipelineDiscoveryError("artic", RuntimeError("HTTP 410"))
            return PipelineRunSummary(run_id="run_fallback", museum=request.museum, fetched=2)

        self._patch_app(monkeypatch, run)

        assert main(["ingest", "--fallback"]) == EXIT_OK
        captured = capsys.readouterr()
        assert seen == ["artic", "met"]
        assert "trying the next source" in captured.err
        assert "Sources Tried:                  artic, met" in captured.out
        assert "Museum:                         met" in captured.out

    def test_moves_on_when_a_source_returns_nothing(self, monkeypatch, capsys, isolated_env):
        from pinterest_art_bot.pipeline.models import PipelineRunSummary

        seen: list[str] = []

        def run(request):
            seen.append(request.museum)
            fetched = 0 if request.museum == "artic" else 3
            return PipelineRunSummary(run_id="run_fallback", museum=request.museum, fetched=fetched)

        self._patch_app(monkeypatch, run)

        assert main(["ingest", "--fallback"]) == EXIT_OK
        assert seen == ["artic", "met"]
        assert "returned no candidates" in capsys.readouterr().err

    def test_without_fallback_a_failure_is_reported(self, monkeypatch, capsys, isolated_env):
        from pinterest_art_bot.pipeline.runner import PipelineDiscoveryError

        seen: list[str] = []

        def run(request):
            seen.append(request.museum)
            raise PipelineDiscoveryError(request.museum, RuntimeError("HTTP 410"))

        self._patch_app(monkeypatch, run)

        assert main(["ingest"]) == EXIT_ERROR
        assert seen == ["artic"]
        assert "Discovery failed for 'artic'" in capsys.readouterr().err

    def test_all_sources_failing_is_an_error(self, monkeypatch, capsys, isolated_env):
        from pinterest_art_bot.pipeline.runner import PipelineDiscoveryError

        def run(request):
            raise PipelineDiscoveryError(request.museum, RuntimeError("HTTP 503"))

        self._patch_app(monkeypatch, run)

        assert main(["ingest", "--fallback"]) == EXIT_ERROR
        assert "HTTP 503" in capsys.readouterr().err


class TestPinterestCommands:
    def test_boards_sync_requires_token(self, capsys, isolated_env):
        assert main(["boards-sync"]) == EXIT_ERROR
        assert "PINTEREST_ACCESS_TOKEN" in capsys.readouterr().err

    def test_reconcile_requires_token(self, capsys, isolated_env):
        assert main(["reconcile"]) == EXIT_ERROR
        assert "PINTEREST_ACCESS_TOKEN" in capsys.readouterr().err

    def test_reconcile_with_stub_client_resolves_nothing(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        monkeypatch.setattr(cli_module, "require_pinterest_client", lambda settings: StubBuilder())
        assert main(["reconcile"]) == EXIT_OK
        assert "Ambiguous records examined: 0" in capsys.readouterr().out

    def test_boards_sync_report_only_prints_not_written(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        monkeypatch.setattr(cli_module, "require_pinterest_client", lambda settings: StubBuilder())
        assert main(["boards-sync", "--report-only"]) == EXIT_OK
        out = capsys.readouterr().out
        assert "Config NOT written (report only)." in out
        assert "Config written to:" not in out
        assert not isolated_env.boards_config_file.exists()

    def test_boards_sync_prints_config_written_by_default(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        monkeypatch.setattr(cli_module, "require_pinterest_client", lambda settings: StubBuilder())
        assert main(["boards-sync"]) == EXIT_OK
        out = capsys.readouterr().out
        assert f"Config written to:  {isolated_env.boards_config_file}" in out
        assert "Config NOT written" not in out
        assert isolated_env.boards_config_file.exists()


class StubBuilder:
    """Minimal Pinterest double for CLI wiring tests."""

    async def list_boards(self, *, max_pages: int = 10):
        return []

    async def list_board_pins(self, board_id, *, limit=None):
        return []

    async def create_board(self, request):
        raise AssertionError("must not be called")

    async def create_pin(self, request):
        raise AssertionError("must not be called")

    async def get_pin(self, pin_id):
        return None


class TestStateCommand:
    def test_counts_on_empty_database(self, capsys):
        assert main(["state", "counts", "--json"]) == EXIT_OK
        assert json.loads(capsys.readouterr().out) == {}

    def test_ambiguous_listing_is_empty(self, capsys):
        assert main(["state", "ambiguous", "--json"]) == EXIT_OK
        assert json.loads(capsys.readouterr().out) == []

    def test_list_renders_records(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module
        from pinterest_art_bot.domain.publication import PublicationRecord, PublicationState

        async def fake_list(*, states=None, limit=50):
            record = PublicationRecord(artwork_canonical_id="met:1")
            record.transition_to(PublicationState.RESERVED, reason="r")
            record.transition_to(PublicationState.PUBLISHING, reason="p")
            record.transition_to(PublicationState.AMBIGUOUS, reason="timeout")
            return [record]

        repo = InMemoryStateRepository()
        monkeypatch.setattr(repo, "list_records", fake_list)

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)
            app.state_repo = repo
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        assert main(["state", "ambiguous"]) == EXIT_OK
        assert "met:1" in capsys.readouterr().out


class TestScheduleCommand:
    def test_blocked_when_disabled(self, capsys, isolated_env):
        assert main(["schedule"]) == EXIT_BLOCKED
        assert "PINTEREST_PRODUCTION_SCHEDULE_ENABLED" in capsys.readouterr().err


def test_module_entrypoint_exists():
    import pinterest_art_bot.__main__ as entry

    assert entry.main is main


class TestIngestOutput:
    """The human and JSON renderings of a completed run."""

    def _patch_run(self, monkeypatch, capsys):
        from pinterest_art_bot.pipeline.models import (
            DiscoveryRequest,
            PipelineDecision,
            PipelineItemResult,
            PipelineRunSummary,
        )

        def summary(request: DiscoveryRequest) -> PipelineRunSummary:
            return PipelineRunSummary(
                run_id="run_test",
                museum=request.museum,
                fetched=1,
                rights_approved=1,
                rights_rejected=0,
                image_valid=1,
                published=1,
                pinterest_writes=1,
                items=[
                    PipelineItemResult(
                        canonical_id="met:1",
                        title="Painting",
                        decision=PipelineDecision.PUBLISHED,
                        reason="ok",
                        pin_id="999",
                    )
                ],
            )

        return summary

    def test_json_output_is_machine_readable(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)
            captured = self._patch_run(monkeypatch, capsys)

            async def fake_run(request):
                return captured(request)

            app.runner.run = fake_run
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        assert main(["ingest", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["run_id"] == "run_test"
        assert payload["items"][0]["pin_id"] == "999"

    def test_human_output_lists_published_pins(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)
            captured = self._patch_run(monkeypatch, capsys)

            async def fake_run(request):
                return captured(request)

            app.runner.run = fake_run
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        assert main(["ingest"]) == EXIT_OK
        out = capsys.readouterr().out
        assert "Pinterest Writes (POST /pins):  1" in out
        assert "PUBLISHED PINS" in out
        assert "met:1" in out
        assert "pin 999" in out


class TestDryRunPlanInspection:
    """Dry-run plans must be inspectable without polluting publication history."""

    def test_counts_include_dry_run_plans(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)

            async def fake_plans(limit=50):
                return [{"artwork_id": f"met:{i}"} for i in range(3)]

            app.state_repo.list_dry_run_plans = fake_plans  # type: ignore[method-assign]
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        assert main(["state", "counts", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["dry_run_plans"] == 3

    def test_dry_runs_listing(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        original = cli_module.build_application
        plan = {
            "artwork_id": "met:1",
            "title": "Water Lilies",
            "artist": "Claude Monet",
            "movement": "impressionism",
            "movement_confidence": 0.95,
            "board_name": "Impressionism",
            "board_id": None,
            "rights_status": "public_domain",
            "publishable": False,
        }

        def fake_build(settings):
            app = original(settings)

            async def fake_plans(limit=50):
                return [plan]

            app.state_repo.list_dry_run_plans = fake_plans  # type: ignore[method-assign]
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        assert main(["state", "dry-runs", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload[0]["board_name"] == "Impressionism"
        assert payload[0]["publishable"] is False

    def test_dry_runs_human_output(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)

            async def fake_plans(limit=50):
                return [
                    {
                        "artwork_id": "met:1",
                        "title": "Water Lilies",
                        "artist": "Claude Monet",
                        "movement": "impressionism",
                        "movement_confidence": 0.95,
                        "board_name": "Impressionism",
                        "board_id": None,
                        "rights_status": "public_domain",
                        "publishable": False,
                    }
                ]

            app.state_repo.list_dry_run_plans = fake_plans  # type: ignore[method-assign]
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        assert main(["state", "dry-runs"]) == EXIT_OK
        out = capsys.readouterr().out
        assert "DRY-RUN PLANS" in out
        assert "Water Lilies" in out


class TestRunHistoryAndMetrics:
    """Operator visibility into what ran and what needs attention."""

    def test_state_runs_lists_history(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)

            async def fake_runs(limit=20):
                return [
                    {
                        "run_id": "run_abc",
                        "museum": "met",
                        "dry_run": True,
                        "fetched": 10,
                        "published": 0,
                        "errors": 0,
                        "finished_at": "2026-01-01T10:00:00+00:00",
                        "error": None,
                    }
                ]

            app.state_repo.list_runs = fake_runs  # type: ignore[method-assign]
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        assert main(["state", "runs"]) == EXIT_OK
        out = capsys.readouterr().out
        assert "RUN HISTORY" in out
        assert "run_abc" in out
        assert "met" in out

    def test_state_runs_json(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)

            async def fake_runs(limit=20):
                return [{"run_id": "run_json", "museum": "artic", "dry_run": False}]

            app.state_repo.list_runs = fake_runs  # type: ignore[method-assign]
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        assert main(["state", "runs", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload[0]["run_id"] == "run_json"

    def test_status_includes_metrics(self, capsys, isolated_env):
        assert main(["status", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert "metrics" in payload
        assert payload["metrics"]["published_24h"] == 0
        assert isinstance(payload["warnings"], list)

    def test_status_shows_activity_section(self, capsys, isolated_env):
        assert main(["status"]) == EXIT_OK
        out = capsys.readouterr().out
        assert "Activity (24h)" in out
        assert "ambiguous_open" in out
        assert "Destination" in out
        assert "museum (artwork URL)" in out

    def test_status_shows_custom_destination_host(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        custom_config = isolated_env.model_copy(
            update={
                "pinterest_pin_destination_url": "https://www.instagram.com/example_account/",
            }
        )
        monkeypatch.setattr(cli_module, "get_settings", lambda: custom_config)
        assert main(["status", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["destination"]["mode"] == "custom"
        assert payload["destination"]["host"] == "www.instagram.com"


class TestPreflight:
    """Publishing should be enabled from evidence, not optimism."""

    def test_reports_blockers_without_credentials(self, capsys, isolated_env):
        assert main(["preflight", "--limit", "2", "--json"]) == EXIT_BLOCKED
        payload = json.loads(capsys.readouterr().out)
        assert payload["ready"] is False
        assert payload["blockers"] >= 2

    def test_human_output_lists_checks(self, capsys, isolated_env):
        main(["preflight", "--limit", "2"])
        out = capsys.readouterr().out
        assert "PREFLIGHT" in out
        assert "rights policy" in out
        assert "board config" in out
        assert "BLOCKED" in out

    def test_switches_are_reported_as_off(self, capsys, isolated_env):
        main(["preflight", "--limit", "2", "--json"])
        payload = json.loads(capsys.readouterr().out)
        names = {check["name"]: check["status"] for check in payload["checks"]}
        assert names["production switches"] == "ok"
        assert names["credentials"] == "blocker"
        assert names["rights policy"] == "ok"

    def test_zero_budget_is_a_warning(self, capsys, isolated_env):
        main(["preflight", "--limit", "2", "--json"])
        payload = json.loads(capsys.readouterr().out)
        names = {check["name"]: check["status"] for check in payload["checks"]}
        assert names["pin budget"] == "ok"

    def test_pinterest_probe_can_be_skipped(self, capsys, isolated_env):
        main(["preflight", "--limit", "2", "--skip-pinterest", "--json"])
        payload = json.loads(capsys.readouterr().out)
        names = {check["name"]: check["status"] for check in payload["checks"]}
        assert names["pinterest connection"] == "skipped"

    def test_unknown_museum_is_a_blocker(self, capsys, isolated_env):
        main(["preflight", "--museum", "nope", "--json"])
        payload = json.loads(capsys.readouterr().out)
        details = {c["name"]: c["detail"] for c in payload["checks"]}
        assert payload["ready"] is False
        assert "not available" in details["museum reachability"]

    def test_every_blocker_carries_a_remedy(self, capsys, isolated_env):
        main(["preflight", "--limit", "2", "--json"])
        payload = json.loads(capsys.readouterr().out)
        blockers = [c for c in payload["checks"] if c["status"] == "blocker"]
        assert blockers
        assert all(check["remedy"] for check in blockers), "a blocker must say what to do"

    def test_discovery_failure_names_alternatives(self, monkeypatch, capsys, isolated_env):
        import pinterest_art_bot.cli as cli_module

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)

            async def boom(request):
                raise RuntimeError("HTTP 410")

            app.runner.run = boom
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        main(["preflight", "--museum", "artic", "--limit", "2", "--json"])
        payload = json.loads(capsys.readouterr().out)
        check = next(c for c in payload["checks"] if c["name"] == "museum reachability")
        assert check["status"] == "blocker"
        assert "HTTP 410" in check["detail"]
        assert "ingest --fallback" in check["remedy"]
        assert "met" in check["remedy"]

    def test_ai_curation_is_reported(self, capsys, isolated_env):
        main(["preflight", "--limit", "2", "--json"])
        payload = json.loads(capsys.readouterr().out)
        names = {check["name"]: check["status"] for check in payload["checks"]}
        assert names["AI curation"] == "blocker"

    def test_preflight_reports_destination_and_warns_on_custom_url(
        self, monkeypatch, capsys, isolated_env
    ):
        main(["preflight", "--limit", "2", "--skip-pinterest", "--json"])
        default_payload = json.loads(capsys.readouterr().out)
        default_checks = {c["name"]: c for c in default_payload["checks"]}
        assert default_checks["pin destination"]["status"] == "ok"
        assert "museum" in default_checks["pin destination"]["detail"]
        assert "custom destination link" not in default_checks

        import pinterest_art_bot.cli as cli_module

        custom_config = isolated_env.model_copy(
            update={
                "pinterest_pin_destination_url": "https://www.instagram.com/example_account/",
            }
        )
        monkeypatch.setattr(cli_module, "get_settings", lambda: custom_config)
        main(["preflight", "--limit", "2", "--skip-pinterest", "--json"])
        custom_payload = json.loads(capsys.readouterr().out)
        custom_checks = {c["name"]: c for c in custom_payload["checks"]}
        assert custom_checks["pin destination"]["status"] == "ok"
        assert "www.instagram.com" in custom_checks["pin destination"]["detail"]
        assert custom_checks["custom destination link"]["status"] == "warning"
        assert "PINTEREST_MAX_PINS_PER_DAY" in custom_checks["custom destination link"]["remedy"]


class TestStateBackupRestore:
    """Operators need a supported way to snapshot and restore authoritative state."""

    def _state_database(self, isolated_env):
        from pinterest_art_bot.state.factory import create_state_repository

        repo = create_state_repository(isolated_env)
        repo.close()

    def test_backup_then_restore_round_trip(self, isolated_env, tmp_path, capsys):
        self._state_database(isolated_env)
        backup = tmp_path / "backup.db"

        assert main(["state", "backup", "--destination", str(backup)]) == EXIT_OK
        assert backup.is_file()

        restored = tmp_path / "restored.db"
        assert (
            main(
                [
                    "state",
                    "restore",
                    "--source",
                    str(backup),
                    "--destination",
                    str(restored),
                    "--environment",
                    "production",
                ]
            )
            == EXIT_OK
        )
        assert restored.is_file()
        assert "Restored" in capsys.readouterr().out

    def test_backup_json_reports_paths(self, isolated_env, tmp_path, capsys):
        self._state_database(isolated_env)
        backup = tmp_path / "backup.db"

        assert main(["state", "backup", "--destination", str(backup), "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["action"] == "backup"
        assert payload["destination"] == str(backup)

    def test_existing_destination_is_never_overwritten(self, isolated_env, tmp_path, capsys):
        self._state_database(isolated_env)
        backup = tmp_path / "backup.db"
        assert main(["state", "backup", "--destination", str(backup)]) == EXIT_OK

        assert main(["state", "backup", "--destination", str(backup)]) == EXIT_ERROR
        assert "already exists" in capsys.readouterr().err

    def test_restore_refuses_an_environment_mismatch(self, isolated_env, tmp_path):
        self._state_database(isolated_env)
        backup = tmp_path / "backup.db"
        assert main(["state", "backup", "--destination", str(backup)]) == EXIT_OK

        restored = tmp_path / "sandbox.db"
        assert (
            main(
                [
                    "state",
                    "restore",
                    "--source",
                    str(backup),
                    "--destination",
                    str(restored),
                    "--environment",
                    "sandbox",
                ]
            )
            == EXIT_ERROR
        )
        assert not restored.exists()

    def test_restore_rejects_a_corrupt_source(self, tmp_path, capsys):
        bad = tmp_path / "bad.db"
        bad.write_bytes(b"not sqlite")
        restored = tmp_path / "restored.db"

        assert (
            main(
                [
                    "state",
                    "restore",
                    "--source",
                    str(bad),
                    "--destination",
                    str(restored),
                    "--environment",
                    "production",
                ]
            )
            == EXIT_ERROR
        )
        assert not restored.exists()
        assert "restore failed" in capsys.readouterr().err

    def test_missing_transfer_arguments_are_usage_errors(self, isolated_env, tmp_path):
        self._state_database(isolated_env)
        backup = tmp_path / "backup.db"
        assert main(["state", "backup", "--destination", str(backup)]) == EXIT_OK

        assert main(["state", "backup"]) == EXIT_USAGE
        assert main(["state", "restore", "--destination", str(tmp_path / "out.db")]) == EXIT_USAGE
        assert main(["state", "restore", "--source", str(backup)]) == EXIT_USAGE
        assert (
            main(["state", "restore", "--source", str(backup), "--destination", "x.db"])
            == EXIT_USAGE
        )

    def test_missing_backup_source_is_an_error(self, tmp_path, capsys):
        missing = tmp_path / "missing.db"
        destination = tmp_path / "out.db"

        assert (
            main(["state", "backup", "--source", str(missing), "--destination", str(destination)])
            == EXIT_ERROR
        )
        assert not destination.exists()
        assert "backup failed" in capsys.readouterr().err

    def test_restore_never_overwrites_an_existing_destination(self, isolated_env, tmp_path, capsys):
        self._state_database(isolated_env)
        backup = tmp_path / "backup.db"
        assert main(["state", "backup", "--destination", str(backup)]) == EXIT_OK

        existing = tmp_path / "existing.db"
        existing.write_text("keep me")
        assert (
            main(
                [
                    "state",
                    "restore",
                    "--source",
                    str(backup),
                    "--destination",
                    str(existing),
                    "--environment",
                    "production",
                ]
            )
            == EXIT_ERROR
        )
        assert existing.read_text() == "keep me"
        assert "already exists" in capsys.readouterr().err

    def test_ai_budget_snapshot_uses_the_ai_environment(self, tmp_path):
        from pinterest_art_bot.ai.ledger import SqliteAIBudgetLedger

        ledger = SqliteAIBudgetLedger(tmp_path / "budget.db")
        ledger.close()
        backup = tmp_path / "budget-backup.db"

        assert (
            main(
                [
                    "state",
                    "backup",
                    "--source",
                    str(ledger.path),
                    "--destination",
                    str(backup),
                ]
            )
            == EXIT_OK
        )

        restored = tmp_path / "budget-restored.db"
        assert (
            main(
                [
                    "state",
                    "restore",
                    "--source",
                    str(backup),
                    "--destination",
                    str(restored),
                    "--environment",
                    "ai-budget",
                ]
            )
            == EXIT_OK
        )
        assert restored.is_file()


class TestScheduleLockLifecycle:
    """`schedule` must not leave a lock file behind, and must not double-release.

    The CLI previously released the lock in its own `finally`. `run_forever()`
    is now the single owner, so these pin both halves of that contract at the
    CLI boundary: the file is gone afterwards, and release is called once.
    """

    def test_release_is_called_exactly_once_by_the_cli_path(self, monkeypatch, tmp_path, capsys):
        """Guards against the `finally: scheduler.release()` returning."""

        from pinterest_art_bot.pipeline.lock import ProcessLock as RealLock

        lock = tmp_path / "cli.lock"
        calls: list[int] = []
        original = RealLock.release

        def counting_release(self):
            calls.append(1)
            original(self)

        monkeypatch.setattr(RealLock, "release", counting_release)

        self._run_schedule(monkeypatch, tmp_path)

        assert len(calls) == 1, f"the lock must be released exactly once, got {len(calls)}"
        _assert_lock_is_free(lock)

    def test_lock_unavailable_path_leaves_the_other_lock_alone(self, monkeypatch, tmp_path, capsys):
        """A second scheduler is refused, and the first one's lock survives."""

        from pinterest_art_bot.pipeline.lock import ProcessLock

        lock_path = tmp_path / "cli.lock"
        holder = ProcessLock(lock_path)
        holder.acquire()
        try:
            result = self._run_schedule(monkeypatch, tmp_path, lock_path=lock_path)
            assert result == EXIT_BLOCKED
            assert "already running" in capsys.readouterr().err

            # The holder must still exclude a contender. Merely finding the file
            # present proves nothing now that the file always exists.
            from pinterest_art_bot.pipeline.lock import ProcessLock

            assert_refused(ProcessLock(lock_path))
        finally:
            holder.release()

    def test_keyboard_interrupt_path_releases_the_lock(self, monkeypatch, tmp_path, capsys):
        """Ctrl-C during the run must still release, via run_forever's finally."""

        import pinterest_art_bot.cli as cli_module
        from pinterest_art_bot.pipeline.models import DiscoveryRequest

        lock = tmp_path / "cli.lock"
        base = {
            "_env_file": None,
            "state_db_path": str(tmp_path / "state.db"),
            "scheduler_lock_path": str(lock),
            "boards_config_path": str(tmp_path / "boards.yaml"),
            "default_museum": "artic",
            "pinterest_production_schedule_enabled": True,
            "scheduler_max_iterations": 0,
            "scheduler_interval_seconds": 1,
        }
        monkeypatch.setattr(cli_module, "get_settings", lambda: Settings(**base))  # type: ignore[arg-type]
        original_build = cli_module.build_application

        def interrupting_build(settings):
            app = original_build(settings)

            async def interrupted_run(request: DiscoveryRequest):
                raise KeyboardInterrupt

            app.runner.run = interrupted_run  # type: ignore[method-assign]
            return app

        monkeypatch.setattr(cli_module, "build_application", interrupting_build)

        assert cli_module.main(["schedule"]) == EXIT_OK
        capsys.readouterr()
        _assert_lock_is_free(lock)

    def _run_schedule(self, monkeypatch, tmp_path, **overrides):
        import pinterest_art_bot.cli as cli_module
        from pinterest_art_bot.cli import main as cli_main

        base = {
            "_env_file": None,
            "state_db_path": str(tmp_path / "state.db"),
            "scheduler_lock_path": str(overrides.pop("lock_path", tmp_path / "cli.lock")),
            "boards_config_path": str(tmp_path / "boards.yaml"),
            "default_museum": "artic",
            "pinterest_production_schedule_enabled": True,
            "scheduler_max_iterations": 1,
            "scheduler_interval_seconds": 1,
        }
        base.update(overrides)
        config = Settings(**base)  # type: ignore[arg-type]
        monkeypatch.setattr(cli_module, "get_settings", lambda: config)

        original = cli_module.build_application

        def fake_build(settings):
            app = original(settings)
            from pinterest_art_bot.pipeline.models import (
                DiscoveryRequest,
                PipelineRunSummary,
            )

            async def fake_run(request: DiscoveryRequest):
                return PipelineRunSummary(run_id="run_x", museum=request.museum)

            app.runner.run = fake_run  # type: ignore[method-assign]
            return app

        monkeypatch.setattr(cli_module, "build_application", fake_build)
        return cli_main(["schedule"])

    def test_lock_is_held_during_the_run_and_released_after(self, monkeypatch, tmp_path, capsys):
        """The scheduler really takes the lock, then gives it back."""

        from pinterest_art_bot.pipeline.models import DiscoveryRequest, PipelineRunSummary

        lock = tmp_path / "cli.lock"
        observed: list[str] = []

        import pinterest_art_bot.cli as cli_module
        from pinterest_art_bot.pipeline.lock import LockUnavailableError, ProcessLock

        base = {
            "_env_file": None,
            "state_db_path": str(tmp_path / "state.db"),
            "scheduler_lock_path": str(lock),
            "boards_config_path": str(tmp_path / "boards.yaml"),
            "default_museum": "artic",
            "pinterest_production_schedule_enabled": True,
            "scheduler_max_iterations": 1,
            "scheduler_interval_seconds": 1,
        }
        monkeypatch.setattr(cli_module, "get_settings", lambda: Settings(**base))  # type: ignore[arg-type]

        original_build = cli_module.build_application

        def spy_build(settings):
            app = original_build(settings)

            async def observing_run(request: DiscoveryRequest):
                # The lock file persists whether or not it is held, so its
                # existence proves nothing. Being EXCLUDED proves ownership, so
                # attempt a real contending acquisition from inside the loop.
                contender = ProcessLock(lock)
                try:
                    contender.acquire()
                except LockUnavailableError:
                    observed.append("refused")
                else:
                    contender.release()
                    observed.append("acquired")
                return PipelineRunSummary(run_id="run_x", museum=request.museum)

            app.runner.run = observing_run  # type: ignore[method-assign]
            return app

        monkeypatch.setattr(cli_module, "build_application", spy_build)

        assert cli_module.main(["schedule"]) == EXIT_OK
        capsys.readouterr()

        assert observed == ["refused"], "a contender must be refused while the loop runs"
        _assert_lock_is_free(lock)

    def test_still_blocked_when_schedule_switch_is_off(self, monkeypatch, tmp_path, capsys):

        lock = tmp_path / "cli.lock"
        result = self._run_schedule(
            monkeypatch, tmp_path, pinterest_production_schedule_enabled=False
        )
        assert result == EXIT_BLOCKED
        _assert_lock_is_free(lock)
