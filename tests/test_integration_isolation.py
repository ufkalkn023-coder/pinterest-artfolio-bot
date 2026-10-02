from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from pinterest_art_bot.config.sandbox import SandboxConfiguration, sandbox_settings
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.pinterest.client import HttpPinterestClient, SafePinterestClient
from pinterest_art_bot.pinterest.errors import ProductionWriteDisabledError
from pinterest_art_bot.pinterest.models import CreatePinRequest
from pinterest_art_bot.state.factory import create_state_repository


def isolated(tmp_path: Path, **changes) -> Settings:
    production = Settings(
        _env_file=None,
        state_db_path=str(tmp_path / "prod.db"),
        scheduler_lock_path=str(tmp_path / "prod.lock"),
        boards_config_path=str(tmp_path / "prod.yaml"),
    )
    sandbox = SandboxConfiguration(
        _env_file=None, access_token="sandbox-only", root_path=tmp_path / "sandbox", **changes
    )
    return sandbox_settings(production, sandbox)


def test_sandbox_has_separate_credentials_paths_and_gates(tmp_path):
    s = isolated(tmp_path, pin_writes_enabled=True)
    assert not s.publish_to_pinterest and not s.can_schedule and not s.can_create_boards
    assert s.can_publish
    assert s.effective_pinterest_token == "sandbox-only"
    assert s.pinterest_access_token == ""
    assert s.pinterest_api_base_url == "https://api-sandbox.pinterest.com/v5"
    assert s.pinterest_max_pins_per_run == s.pinterest_max_pins_per_day == 1
    assert s.state_db_file.parent == (tmp_path / "sandbox").resolve()


def test_sandbox_zero_write_caps_are_preserved(tmp_path):
    s = isolated(tmp_path, pin_write_limit_per_run=0, pin_write_limit_per_day=0)
    assert s.pinterest_max_pins_per_run == s.pinterest_max_pins_per_day == 0


def test_sandbox_refuses_shared_production_token(tmp_path):
    p = Settings(_env_file=None, pinterest_access_token="same")
    with pytest.raises(ValueError, match="token"):
        sandbox_settings(
            p, SandboxConfiguration(_env_file=None, access_token="same", root_path=tmp_path)
        )


def test_sandbox_refuses_shared_or_symlinked_paths(tmp_path):
    p = Settings(_env_file=None, state_db_path=str(tmp_path / "sandbox" / "state.db"))
    with pytest.raises(ValueError, match="isolat"):
        sandbox_settings(p, SandboxConfiguration(_env_file=None, root_path=tmp_path / "sandbox"))
    (tmp_path / "sandbox").symlink_to(tmp_path / "production", target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        sandbox_settings(
            Settings(_env_file=None),
            SandboxConfiguration(_env_file=None, root_path=tmp_path / "sandbox"),
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"pinterest_api_base_url": "https://api.pinterest.com/v5"},
        {"publish_to_pinterest": True},
        {"pinterest_auto_create_boards": True},
        {"pinterest_production_schedule_enabled": True},
        {"pinterest_max_pins_per_day": 2},
        {"pinterest_max_pins_per_run": 2},
    ],
)
def test_sandbox_rejects_unsafe_mutation(tmp_path, changes):
    s = isolated(tmp_path)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **(s.model_dump() | changes))


def test_sandbox_transport_cannot_use_production_endpoint(tmp_path):
    s = isolated(tmp_path)
    with pytest.raises(ValueError, match="endpoint"):
        HttpPinterestClient(s, client=httpx.AsyncClient(base_url="https://api.pinterest.com/v5"))


def test_state_cannot_cross_environment_even_when_copied(tmp_path):
    import shutil

    p = Settings(_env_file=None, state_db_path=str(tmp_path / "prod.db"))
    r = create_state_repository(p)
    r.close()
    s = isolated(tmp_path)
    s.state_db_file.parent.mkdir(parents=True)
    shutil.copyfile(p.state_db_file, s.state_db_file)
    with pytest.raises(ValueError, match="environment"):
        create_state_repository(s)


def test_sandbox_database_restart_preserves_label(tmp_path):
    s = isolated(tmp_path)
    r = create_state_repository(s)
    r.close()
    r = create_state_repository(s)
    r.close()
    p = Settings(_env_file=None, state_db_path=s.state_db_path)
    with pytest.raises(ValueError, match="environment"):
        create_state_repository(p)


async def test_sandbox_safe_client_caps_actual_posts_and_never_retries(tmp_path):
    attempts = []

    def transport(request):
        attempts.append(request)
        raise httpx.ReadTimeout("uncertain")

    s = isolated(tmp_path, pin_writes_enabled=True)
    async with httpx.AsyncClient(
        base_url=s.pinterest_api_base_url, transport=httpx.MockTransport(transport)
    ) as h:
        safe = SafePinterestClient(HttpPinterestClient(s, client=h), s)
        pin = CreatePinRequest(
            board_id="test-board", title="Art", description="CC0", media_base64="AA=="
        )
        from pinterest_art_bot.pinterest.errors import PinterestAmbiguousWriteError

        with pytest.raises(PinterestAmbiguousWriteError):
            await safe.create_pin(pin)
        with pytest.raises(ProductionWriteDisabledError):
            await safe.create_pin(pin)
    assert len(attempts) == 1
    assert attempts[0].url.host == "api-sandbox.pinterest.com"


async def test_sandbox_unowned_ambiguous_and_group_ids_cannot_reappear(tmp_path):
    from pinterest_art_bot.bootstrap import build_application
    from pinterest_art_bot.domain.publication import BoardTarget
    from pinterest_art_bot.pinterest.sandbox import discover_sandbox_boards

    s = isolated(tmp_path)
    app = build_application(s)

    def respond(request):
        if request.url.path.endswith("/user_account"):
            return httpx.Response(200, json={"username": "owner"})
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "1",
                        "name": "Baroque Art",
                        "owner": {"username": "owner"},
                        "collaborator_count": 0,
                    },
                    {
                        "id": "2",
                        "name": "Rococo Art",
                        "owner": {"username": "someone-else"},
                        "collaborator_count": 0,
                    },
                    {
                        "id": "3",
                        "name": "Impressionism",
                        "owner": {"username": "owner"},
                        "collaborator_count": 1,
                    },
                    {"id": "4", "name": "Romanticism", "owner": {"username": "owner"}},
                    {
                        "id": "5",
                        "name": "Realism",
                        "owner": {"username": "owner"},
                        "collaborator_count": 0,
                    },
                    {
                        "id": "6",
                        "name": "realism",
                        "owner": {"username": "owner"},
                        "collaborator_count": 0,
                    },
                ],
                "bookmark": None,
            },
        )

    async with httpx.AsyncClient(
        base_url=s.pinterest_api_base_url, transport=httpx.MockTransport(respond)
    ) as h:
        client = SafePinterestClient(HttpPinterestClient(s, client=h), s)
        app.pinterest_client = client
        app.runner.pinterest_client = client
        app.runner.publisher._client = client
        report = await discover_sandbox_boards(app, max_pages=1)
        assert report.matched_count == 1
        assert report.ambiguous_keys == ["realism"]
        await app.runner._load_remote_board_ids()
        for key, name in [
            ("rococo", "Rococo Art"),
            ("impressionism", "Impressionism"),
            ("romanticism", "Romanticism"),
            ("realism", "Realism"),
        ]:
            assert (
                app.runner.publisher.resolve_board_id(BoardTarget(board_key=key, board_name=name))
                is None
            )
    app.close()


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_canary_full_pipeline_one_post_durable_state_and_read_reconciliation(
    tmp_path, sample_artwork, test_image_bytes, ambiguous
):
    from pinterest_art_bot.bootstrap import build_application
    from pinterest_art_bot.domain.artwork import ArtworkIdentity
    from pinterest_art_bot.domain.publication import PublicationState
    from pinterest_art_bot.pinterest.sandbox import run_sandbox_canary
    from tests.ai_fixtures import safe_analysis_service
    from tests.conftest import FakeMuseumProvider

    s = isolated(tmp_path, pin_writes_enabled=True)
    s = Settings(_env_file=None, **(s.model_dump() | {"growth_optimizer_enabled": True}))
    app = build_application(s)
    art = sample_artwork.model_copy(
        update={"identity": ArtworkIdentity(source="cleveland", source_object_id="100")}
    )
    app.runner.providers = {"cleveland": FakeMuseumProvider([art])}
    app.runner.analysis_service = safe_analysis_service(s, app.state_repo, app.boards_config)
    calls = []
    returned_pin = None

    def respond(request):
        nonlocal returned_pin
        calls.append(request)
        if request.url.host != "api-sandbox.pinterest.com":
            return httpx.Response(
                200, content=test_image_bytes, headers={"Content-Type": "image/jpeg"}
            )
        if request.url.path.endswith("/user_account"):
            return httpx.Response(200, json={"username": "owner"})
        if request.url.path.endswith("/boards"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "board-1",
                            "name": "Post-Impressionism",
                            "owner": {"username": "owner"},
                            "collaborator_count": 0,
                        }
                    ],
                    "bookmark": None,
                },
            )
        if request.method == "POST":
            import json

            body = json.loads(request.content)
            returned_pin = {"id": "pin-1", "board_id": body["board_id"], "link": body["link"]}
            if ambiguous:
                raise httpx.ReadTimeout("server accepted, response lost")
            return httpx.Response(201, json=returned_pin)
        if request.url.path.endswith("/pins"):
            return httpx.Response(200, json={"items": [returned_pin], "bookmark": None})
        return httpx.Response(200, json=returned_pin)

    async with httpx.AsyncClient(
        base_url=s.pinterest_api_base_url, transport=httpx.MockTransport(respond)
    ) as h:
        client = SafePinterestClient(HttpPinterestClient(s, client=h), s)
        app.pinterest_client = client
        app.runner.pinterest_client = client
        app.runner.publisher._client = client
        result = await run_sandbox_canary(app, object_id="100", http_client=h)
        assert result["run"]["pinterest_write_attempts"] == 1
        assert "growth_explanation" in result["run"]["items"][0]["raw_details"]
        record = await app.state_repo.get_record("cleveland:100")
        assert record.state == PublicationState.PUBLISHED
        assert record.pin_id == "pin-1"
        assert await app.state_repo.artwork_was_published("cleveland:100")
        assert len(await app.state_repo.list_work_identities()) == 1
        assert result["reconciliation"]
        # Re-running in the same day cannot post again, including after ambiguity resolved.
        await run_sandbox_canary(app, object_id="100", http_client=h)
    assert len([call for call in calls if call.method == "POST"]) == 1
    assert all(
        call.url.host == "api-sandbox.pinterest.com" for call in calls if call.method == "POST"
    )
    app.close()
