"""Tests for settings, the application graph, and the scheduler gate."""

import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from pinterest_art_bot.bootstrap import (
    Application,
    build_application,
    build_pinterest_client,
    require_pinterest_client,
)
from pinterest_art_bot.config.settings import Settings, build_settings
from pinterest_art_bot.media.validation import MediaValidator
from pinterest_art_bot.pinterest.client import SafePinterestClient, StubPinterestClient
from pinterest_art_bot.pinterest.errors import PinterestAuthError
from pinterest_art_bot.pipeline.models import DiscoveryRequest
from pinterest_art_bot.pipeline.scheduler import ScheduleDisabledError, Scheduler
from pinterest_art_bot.state.sqlite import SqliteStateRepository


def settings(tmp_path: Path, **overrides) -> Settings:
    """Isolated settings pointing at temporary runtime state.

    ``scheduler_lock_path`` must be isolated here too: Scheduler falls back to
    ``ProcessLock(Path(settings.scheduler_lock_path))``, so without this a test
    that actually reaches ``acquire()`` rewrites the repository's real
    ``data/scheduler.lock``.
    """
    base = {
        "_env_file": None,
        "state_db_path": str(tmp_path / "state.db"),
        "scheduler_lock_path": str(tmp_path / "scheduler.lock"),
        "boards_config_path": str(Path("config/boards.yaml")),
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


class TestSettingsDefaults:
    def test_all_production_switches_off(self):
        config = Settings(_env_file=None)  # type: ignore[call-arg]
        assert config.publish_to_pinterest is False
        assert config.pinterest_auto_create_boards is False
        assert config.pinterest_production_schedule_enabled is False
        assert config.rights_enforce_strict is True
        assert config.can_publish is False
        assert config.can_schedule is False

    def test_build_settings_can_skip_env_file(self):
        assert build_settings(load_env_file=False).can_publish is False

    def test_effective_budget_never_exceeds_daily_cap(self):
        config = Settings(  # type: ignore[call-arg]
            _env_file=None, pinterest_max_pins_per_run=100, pinterest_max_pins_per_day=10
        )
        assert config.effective_max_pins_per_run == 10

    def test_paths_resolve(self):
        config = Settings(  # type: ignore[call-arg]
            _env_file=None, state_db_path="data/x.db", boards_config_path="config/y.yaml"
        )
        assert config.state_db_file.name == "x.db"
        assert config.boards_config_file.name == "y.yaml"

    def test_token_whitespace_is_not_a_credential(self):
        config = Settings(_env_file=None, pinterest_access_token="   ")  # type: ignore[call-arg]
        assert config.is_pinterest_configured is False

    def test_invalid_threshold_rejected(self):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, movement_confidence_auto_threshold=1.5)  # type: ignore[call-arg]

    def test_invalid_concurrency_rejected(self):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, pipeline_max_concurrency=0)  # type: ignore[call-arg]


class TestPinterestClientConstruction:
    def test_no_client_without_token(self):
        assert build_pinterest_client(Settings(_env_file=None)) is None  # type: ignore[call-arg]

    def test_require_client_raises_without_token(self):
        with pytest.raises(PinterestAuthError, match="PINTEREST_ACCESS_TOKEN"):
            require_pinterest_client(Settings(_env_file=None))  # type: ignore[call-arg]

    def test_client_is_always_wrapped(self, tmp_path):
        config = settings(tmp_path, publish_to_pinterest=True, pinterest_access_token="tok")
        client = build_pinterest_client(config)
        assert isinstance(client, SafePinterestClient)
        assert isinstance(client.inner, object)
        assert not isinstance(client.inner, StubPinterestClient)


class TestApplicationGraph:
    def test_builds_without_credentials(self, tmp_path):
        app = build_application(settings(tmp_path))
        assert isinstance(app, Application)
        assert app.pinterest_client is None
        assert isinstance(app.state_repo, SqliteStateRepository)
        assert app.runner.pinterest_client is None
        app.close()

    def test_components_are_wired_from_settings(self, tmp_path):
        config = settings(
            tmp_path,
            min_image_width=1000,
            max_image_file_size_mb=8,
            movement_confidence_auto_threshold=0.9,
            allow_medium_confidence_routing=True,
        )
        app = build_application(config)

        assert isinstance(app.runner.media_validator, MediaValidator)
        assert app.runner.media_validator.requirements.min_width == 1000
        assert app.runner.media_validator.requirements.max_file_size_bytes == 8 * 1024 * 1024
        assert app.runner.rights_evaluator.enforce_strict is True
        assert app.runner.router._allow_medium is True
        assert app.runner.curator is not None
        assert set(app.runner.providers) == set(app.registry.source_ids)
        app.close()

    def test_in_memory_state_option(self, tmp_path):
        app = build_application(settings(tmp_path), in_memory_state=True)
        assert not (tmp_path / "state.db").exists()
        app.close()

    def test_shipped_boards_config_is_loaded(self, tmp_path):
        app = build_application(settings(tmp_path))
        assert len(app.boards_config.boards) > 10
        app.close()

    def test_missing_boards_file_falls_back_to_defaults(self, tmp_path):
        app = build_application(settings(tmp_path, boards_config_path=str(tmp_path / "nope.yaml")))
        assert len(app.boards_config.boards) > 10
        app.close()

    def test_publishing_without_ai_or_opt_in_is_refused(self, tmp_path):
        config = settings(
            tmp_path,
            publish_to_pinterest=True,
            pinterest_access_token="tok",
            ai_curation_enabled=False,
            publish_without_ai_review=False,
        )
        with pytest.raises(ValueError, match="Autonomous publishing requires AI_CURATION_ENABLED"):
            build_application(config)

    def test_publishing_allowed_with_publish_without_ai_review(self, tmp_path):
        config = settings(
            tmp_path,
            publish_to_pinterest=True,
            pinterest_access_token="tok",
            ai_curation_enabled=False,
            publish_without_ai_review=True,
        )
        app = build_application(config)
        assert app.settings.can_publish is True
        assert app.runner.analysis_service is None
        app.close()


class TestSchedulerGate:
    def test_refuses_to_start_when_disabled(self, tmp_path):

        app = build_application(settings(tmp_path))
        scheduler = Scheduler(app.runner, app.state_repo, app.settings)
        with pytest.raises(ScheduleDisabledError, match="PINTEREST_PRODUCTION_SCHEDULE_ENABLED"):
            asyncio.run(scheduler.run_forever())
        app.close()

    def test_runs_configured_number_of_iterations(self, tmp_path):

        app = build_application(
            settings(
                tmp_path,
                pinterest_production_schedule_enabled=True,
                scheduler_max_iterations=2,
                scheduler_interval_seconds=1,
                default_museum="artic",
            )
        )

        calls: list[DiscoveryRequest] = []

        async def fake_run(request: DiscoveryRequest):
            calls.append(request)
            from pinterest_art_bot.pipeline.models import PipelineRunSummary

            return PipelineRunSummary(run_id="run_x", museum=request.museum)

        app.runner.run = fake_run  # type: ignore[method-assign]
        scheduler = Scheduler(app.runner, app.state_repo, app.settings)
        results = asyncio.run(scheduler.run_forever())

        assert len(results) == 2
        assert len(calls) == 2
        assert calls[0].publish is False  # publishing stays off
        app.close()

    def test_run_once_isolates_failures(self, tmp_path):
        app = build_application(settings(tmp_path))
        runner = app.runner

        async def boom(request: DiscoveryRequest):
            raise RuntimeError("museum down")

        runner.run = boom  # type: ignore[method-assign]
        scheduler = Scheduler(runner, app.state_repo, app.settings)
        result = asyncio.run(scheduler.run_once())

        assert result.errors == 1
        assert result.published == 0
        app.close()


def test_scheduler_stop_event(tmp_path):

    app = build_application(settings(tmp_path))
    scheduler = Scheduler(app.runner, app.state_repo, app.settings)
    scheduler.request_stop()
    assert isinstance(scheduler, Scheduler)
    app.close()


class TestSchedulerLockIntegration:
    """The scheduler holds a single-instance lock for its lifetime."""

    async def test_second_scheduler_is_refused(self, tmp_path):
        from pinterest_art_bot.pipeline.lock import LockUnavailableError, ProcessLock
        from pinterest_art_bot.pipeline.scheduler import Scheduler

        app = build_application(
            settings(
                tmp_path,
                pinterest_production_schedule_enabled=True,
                scheduler_max_iterations=1,
                scheduler_lock_path=str(tmp_path / "scheduler.lock"),
            )
        )
        first = Scheduler(
            app.runner, app.state_repo, app.settings, lock=ProcessLock(tmp_path / "a.lock")
        )
        first._lock.acquire()

        second = Scheduler(
            app.runner, app.state_repo, app.settings, lock=ProcessLock(tmp_path / "a.lock")
        )
        # Bounded: a regression to a BLOCKING flock would otherwise hang here.
        with pytest.raises(LockUnavailableError):
            await asyncio.wait_for(second.run_forever(), timeout=10)

        first.release()
        app.close()

    def test_lock_path_comes_from_settings(self, tmp_path):
        config = settings(tmp_path, scheduler_lock_path=str(tmp_path / "custom.lock"))
        assert config.scheduler_lock_path.endswith("custom.lock")

    def test_release_is_safe_without_a_run(self, tmp_path):
        from pinterest_art_bot.pipeline.scheduler import Scheduler

        app = build_application(settings(tmp_path))
        scheduler = Scheduler(app.runner, app.state_repo, app.settings)
        scheduler.release()  # must not raise
        app.close()

    def test_helper_isolates_the_scheduler_lock_path(self, tmp_path):
        """Tests must never point the scheduler at the repository's real lock."""
        config = settings(tmp_path)
        assert Path(config.scheduler_lock_path).parent == tmp_path

    def test_production_default_lock_path_is_unchanged(self):
        """Isolation is a test concern; the shipped default must stay put."""
        default = Settings(_env_file=None).scheduler_lock_path  # type: ignore[call-arg]
        assert default == "data/scheduler.lock"

    def test_running_the_loop_does_not_touch_the_repo_lock(self, tmp_path):
        """A full scheduler run must leave the repository's runtime lock alone.

        Scheduler falls back to ProcessLock(settings.scheduler_lock_path), so a
        helper that failed to isolate the path would rewrite the real lock file
        and this test would fail.
        """
        # Anchored to the repo root, not the CWD, so the assertion cannot pass
        # vacuously when pytest is run from a subdirectory.
        repo_root = Path(__file__).resolve().parents[1]
        repo_lock = repo_root / "data" / "scheduler.lock"
        before = repo_lock.read_bytes() if repo_lock.exists() else None

        app = build_application(
            settings(
                tmp_path,
                pinterest_production_schedule_enabled=True,
                scheduler_max_iterations=1,
                scheduler_interval_seconds=1,
                default_museum="artic",
            )
        )

        from pinterest_art_bot.pipeline.models import PipelineRunSummary

        async def fake_run(request: DiscoveryRequest):
            return PipelineRunSummary(run_id="run_x", museum=request.museum)

        app.runner.run = fake_run  # type: ignore[method-assign]
        scheduler = Scheduler(app.runner, app.state_repo, app.settings)
        try:
            asyncio.run(scheduler.run_forever())
            after = repo_lock.read_bytes() if repo_lock.exists() else None
        finally:
            # On a regression the run rewrites the repo lock. Put it back, so a
            # failing test cannot leave the real runtime state altered.
            if before is None:
                repo_lock.unlink(missing_ok=True)
            elif not repo_lock.exists() or repo_lock.read_bytes() != before:
                repo_lock.write_bytes(before)
            app.close()

        assert after == before, "tests must not write the repository's data/scheduler.lock"


class TestNewSettings:
    def test_retention_defaults(self):
        config = Settings(_env_file=None)  # type: ignore[call-arg]
        assert config.state_run_retention_seconds == 2592000
        assert config.state_fingerprint_retention_seconds == 15552000
        assert config.reconcile_max_records == 20
        assert config.reconcile_max_pages_per_board == 10

    def test_retention_can_be_disabled(self):
        config = Settings(  # type: ignore[call-arg]
            _env_file=None, state_run_retention_seconds=0, state_fingerprint_retention_seconds=0
        )
        assert config.state_run_retention_seconds == 0
        assert config.state_fingerprint_retention_seconds == 0

    def test_reconcile_limits_are_validated(self):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, reconcile_max_records=0)  # type: ignore[call-arg]

    def test_status_exposes_retention_and_reconcile_budgets(self, capsys, isolated_env=None):
        import json as _json

        from pinterest_art_bot.cli import main

        assert main(["status", "--json"]) == 0
        payload = _json.loads(capsys.readouterr().out)
        assert "retention" in payload
        assert payload["reconcile"]["max_records"] == 20
        assert payload["retention"]["runs_seconds"] == 2592000


@pytest.mark.parametrize("status", ["unknown", "restricted", "copyrighted", "attribution_required"])
def test_deny_rights_status_cannot_be_configured_for_automatic_publication(status):
    with pytest.raises(ValueError, match="permissive rights"):
        Settings(_env_file=None, rights_auto_publishable_statuses=[status])


class TestDestinationSettings:
    def test_empty_or_unset_destination_normalizes_to_none(self):
        assert Settings(_env_file=None).pinterest_pin_destination_url is None  # type: ignore[call-arg]
        assert (
            Settings(
                _env_file=None, pinterest_pin_destination_url="   "
            ).pinterest_pin_destination_url  # type: ignore[call-arg]
            is None
        )

    def test_valid_https_destination_is_accepted(self):
        url = "https://www.instagram.com/example_account/"
        config = Settings(_env_file=None, pinterest_pin_destination_url=url)  # type: ignore[call-arg]
        assert config.pinterest_pin_destination_url == url

    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://www.instagram.com/example_account/",
            "/example_account/",
            "www.instagram.com/example_account/",
            "https://",
            "https:///example_account/",
        ],
    )
    def test_invalid_destination_url_is_rejected(self, bad_url):
        with pytest.raises(ValidationError, match="PINTEREST_PIN_DESTINATION_URL"):
            Settings(_env_file=None, pinterest_pin_destination_url=bad_url)  # type: ignore[call-arg]

    async def test_dry_run_plan_reflects_wired_destination_without_side_effects(self, tmp_path):
        from io import BytesIO

        import httpx
        from PIL import Image

        from pinterest_art_bot.domain.artwork import Artwork, ArtworkIdentity, ImageInfo
        from pinterest_art_bot.domain.publication import PublicationState
        from pinterest_art_bot.pipeline.models import DiscoveryMode, DiscoveryRequest

        dest = "https://www.instagram.com/example_account/"
        cta = "Follow for daily art."
        app = build_application(
            settings(
                tmp_path,
                pinterest_pin_destination_url=dest,
                pinterest_pin_call_to_action=cta,
            )
        )
        try:
            artwork = Artwork(
                identity=ArtworkIdentity(source="artic", source_object_id="999"),
                title="Impression, Sunrise",
                artist_name="Claude Monet",
                creation_date_text="1872",
                medium="Oil on canvas",
                style_raw="Impressionism",
                museum_name="Art Institute of Chicago",
                museum_object_url="https://www.artic.edu/artworks/999",
                public_domain=True,
                primary_image=ImageInfo(url="https://example.com/monet.jpg", width=800, height=800),
            )

            class FakeProvider:
                source_id = "artic"

                async def get_artwork(self, object_id: str):
                    return artwork

            buf = BytesIO()
            Image.new("RGB", (800, 800), (120, 140, 160)).save(buf, format="JPEG")
            image_bytes = buf.getvalue()
            transport = httpx.MockTransport(
                lambda req: httpx.Response(
                    200, headers={"Content-Type": "image/jpeg"}, content=image_bytes
                )
            )
            app.runner.providers = {"artic": FakeProvider()}  # type: ignore[assignment]

            async with httpx.AsyncClient(transport=transport) as http_client:
                summary = await app.runner.run(
                    DiscoveryRequest(
                        museum="artic",
                        object_ids=["999"],
                        mode=DiscoveryMode.OBJECT_ID,
                        publish=False,
                    ),
                    http_client=http_client,
                )
            assert summary.ready_dry_run_plans == 1
            assert summary.plans[0].pin_metadata.link == dest
            assert cta in summary.plans[0].pin_metadata.description
            assert "Source: Art Institute of Chicago" in summary.plans[0].pin_metadata.description
            assert await app.state_repo.count_records_by_state(PublicationState.PUBLISHED) == 0
        finally:
            app.close()
