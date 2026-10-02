import httpx
import pytest

from pinterest_art_bot.boards.config import BoardConfig, BoardsConfiguration
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.pinterest.boards_sync import sync_board_ids, write_boards_config
from pinterest_art_bot.pinterest.client import HttpPinterestClient
from pinterest_art_bot.pinterest.errors import PinterestIncompleteScanError


async def test_complete_discovery_empty_pages_and_no_writes(tmp_path):
    calls = []

    def respond(request):
        calls.append(request)
        if request.url.params.get("bookmark") == "next":
            return httpx.Response(
                200, json={"items": [{"id": "77", "name": "  BAROQUE Art "}], "bookmark": None}
            )
        return httpx.Response(200, json={"items": [], "bookmark": "next"})

    config = BoardsConfiguration(
        boards=[BoardConfig(board_key="baroque", board_name="Baroque Art")]
    )
    s = Settings(_env_file=None, pinterest_access_token="token")
    async with httpx.AsyncClient(
        base_url=s.pinterest_api_base_url, transport=httpx.MockTransport(respond)
    ) as h:
        result = await sync_board_ids(config, HttpPinterestClient(s, client=h), max_pages=2)
    assert result.matched[0].match_kind == "normalized"
    assert result.matched[0].remote_name == "  BAROQUE Art "
    assert result.matched[0].board_id == "77"
    assert all(c.method == "GET" for c in calls)


async def test_incomplete_scan_does_not_change_ids():
    def respond(request):
        return httpx.Response(200, json={"items": [], "bookmark": "next"})

    config = BoardsConfiguration(
        boards=[BoardConfig(board_key="baroque", board_name="Baroque Art", board_id="old")]
    )
    s = Settings(_env_file=None, pinterest_access_token="token")
    async with httpx.AsyncClient(
        base_url=s.pinterest_api_base_url, transport=httpx.MockTransport(respond)
    ) as h:
        with pytest.raises(PinterestIncompleteScanError):
            await sync_board_ids(config, HttpPinterestClient(s, client=h), max_pages=1)
    assert config.boards[0].board_id == "old"


async def test_missing_ambiguous_stale_ids_cleared_and_persisted(tmp_path):
    def respond(request):
        return httpx.Response(
            200,
            json={
                "items": [{"id": "1", "name": "Baroque Art"}, {"id": "2", "name": "baroque art"}],
                "bookmark": None,
            },
        )

    config = BoardsConfiguration(
        boards=[
            BoardConfig(board_key="baroque", board_name="Baroque Art", board_id="stale"),
            BoardConfig(board_key="rococo", board_name="Rococo Art", board_id="old"),
        ]
    )
    s = Settings(_env_file=None, pinterest_access_token="token")
    async with httpx.AsyncClient(
        base_url=s.pinterest_api_base_url, transport=httpx.MockTransport(respond)
    ) as h:
        result = await sync_board_ids(config, HttpPinterestClient(s, client=h))
    assert result.ambiguous_keys == ["baroque"]
    assert result.unmatched_keys == ["rococo"]
    assert all(b.board_id is None for b in config.boards)
    path = tmp_path / "boards.yaml"
    path.write_text('boards:\n  baroque:\n    board_id: "stale"\n  rococo:\n    board_id: "old"\n')
    write_boards_config(config, path)
    assert "stale" not in path.read_text() and "old" not in path.read_text()


async def test_unique_exact_match():
    config = BoardsConfiguration(
        boards=[BoardConfig(board_key="baroque", board_name="Baroque Art")]
    )
    from pinterest_art_bot.pinterest.client import StubPinterestClient
    from pinterest_art_bot.pinterest.models import CreateBoardRequest

    client = StubPinterestClient()
    await client.create_board(CreateBoardRequest(name="Baroque Art"))
    report = await sync_board_ids(config, client)
    assert report.matched[0].match_kind == "exact"
