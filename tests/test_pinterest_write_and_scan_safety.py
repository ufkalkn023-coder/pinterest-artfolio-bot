"""Regression tests for single-shot writes and evidence-based reconciliation."""

import json

import httpx
import pytest

from pinterest_art_bot.boards.config import BoardsConfiguration
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.domain.publication import BoardTarget, PublicationRecord, PublicationState
from pinterest_art_bot.pinterest.boards_sync import sync_board_ids
from pinterest_art_bot.pinterest.client import HttpPinterestClient
from pinterest_art_bot.pinterest.errors import PinterestAmbiguousWriteError, PinterestError
from pinterest_art_bot.pinterest.models import CreateBoardRequest, CreatePinRequest
from pinterest_art_bot.pinterest.reconciliation import (
    AmbiguousWriteReconciler,
    ReconciliationOutcome,
)
from pinterest_art_bot.state.repository import InMemoryStateRepository


def settings():
    return Settings(_env_file=None, pinterest_access_token="test-token", pinterest_calls_per_hour=0)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("kind", ["pin", "board"])
@pytest.mark.parametrize("follow_redirects", [False, True])
async def test_redirects_are_ambiguous_without_following(status, kind, follow_redirects):
    sent = []

    def handler(request):
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(status, headers={"Location": "/v5/redirected"})
        return httpx.Response(201, json={"id": "1", "name": "Test", "board_id": "5"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://api.test/v5",
        follow_redirects=follow_redirects,
    ) as http:
        client = HttpPinterestClient(settings(), client=http)
        with pytest.raises(PinterestAmbiguousWriteError) as error:
            if kind == "pin":
                await client.create_pin(CreatePinRequest(board_id="5", title="T", description="D"))
            else:
                await client.create_board(CreateBoardRequest(name="Test"))
        assert error.value.status_code == status
        assert len(sent) == 1
        assert sent[0].method == "POST"
        assert http.follow_redirects is follow_redirects


@pytest.mark.parametrize("status", [202, 204, 206, 300, 304])
async def test_unprovable_write_status_is_ambiguous(status):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status)),
        base_url="https://api.test/v5",
    ) as http:
        with pytest.raises(PinterestAmbiguousWriteError) as error:
            await HttpPinterestClient(settings(), client=http).create_pin(
                CreatePinRequest(board_id="5", title="T", description="D")
            )
        assert error.value.status_code == status


@pytest.mark.parametrize(
    "kind,payload",
    [
        ("pin", {"id": "1", "board_id": "5", "title": {"bad": "shape"}}),
        ("board", {"id": "1", "name": "Test", "description": {"bad": "shape"}}),
        ("pin", {"id": {"bad": "shape"}, "board_id": "5"}),
        ("board", {"id": "1", "name": {"bad": "shape"}}),
    ],
)
async def test_malformed_successful_model_is_ambiguous(kind, payload):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(201, json=payload)),
        base_url="https://api.test/v5",
    ) as http:
        client = HttpPinterestClient(settings(), client=http)
        with pytest.raises(PinterestAmbiguousWriteError) as error:
            if kind == "pin":
                await client.create_pin(CreatePinRequest(board_id="5", title="T", description="D"))
            else:
                await client.create_board(CreateBoardRequest(name="Test"))
        assert error.value.status_code == 201


async def test_base64_request_uses_official_media_source_shape():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(201, json={"id": "1", "board_id": "5"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://api.test/v5",
    ) as http:
        await HttpPinterestClient(settings(), client=http).create_pin(
            CreatePinRequest(board_id="5", title="T", description="D", media_base64="aGVsbG8=")
        )
    assert sent[0]["media_source"] == {
        "source_type": "image_base64",
        "content_type": "image/jpeg",
        "data": "aGVsbG8=",
    }
    assert "media_base64" not in sent[0]


async def ambiguous_record(repo):
    record = PublicationRecord(
        artwork_canonical_id="test:1",
        run_id="run-1",
        link="https://example.org/target",
        board_target=BoardTarget(board_key="test", board_name="Test", board_id="5"),
    )
    record.transition_to(PublicationState.PUBLISHING, reason="write")
    record.transition_to(PublicationState.AMBIGUOUS, reason="timeout")
    await repo.save_record(record)
    return record


@pytest.mark.parametrize(
    "items,bookmark",
    [
        ([], "next"),
        ([{"id": "other", "board_id": "5"}], "next"),
        ([{"unexpected": "shape"}], None),
    ],
)
async def test_incomplete_scan_does_not_prove_absence(items, bookmark):
    repo = InMemoryStateRepository()
    record = await ambiguous_record(repo)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"items": items, "bookmark": bookmark},
            )
        ),
        base_url="https://api.test/v5",
    ) as http:
        result = await AmbiguousWriteReconciler(
            HttpPinterestClient(settings(), client=http),
            repo,
            max_pages_per_board=1,
        ).reconcile_record(record)
    assert result.outcome == ReconciliationOutcome.MANUAL_REVIEW_REQUIRED
    assert record.state == PublicationState.AMBIGUOUS


async def test_partial_scan_can_confirm_a_matching_pin():
    repo = InMemoryStateRepository()
    record = await ambiguous_record(repo)
    payload = {"items": [{"id": "1", "board_id": "5", "link": record.link}], "bookmark": "next"}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        base_url="https://api.test/v5",
    ) as http:
        result = await AmbiguousWriteReconciler(
            HttpPinterestClient(settings(), client=http),
            repo,
            max_pages_per_board=1,
        ).reconcile_record(record)
    assert result.outcome == ReconciliationOutcome.PUBLISHED
    assert record.pin_id == "1"


async def test_complete_full_page_proves_absence():
    repo = InMemoryStateRepository()
    record = await ambiguous_record(repo)
    payload = {"items": [{"id": str(i), "board_id": "5"} for i in range(100)], "bookmark": None}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        base_url="https://api.test/v5",
    ) as http:
        result = await AmbiguousWriteReconciler(
            HttpPinterestClient(settings(), client=http),
            repo,
            max_pages_per_board=1,
        ).reconcile_record(record)
    assert result.outcome == ReconciliationOutcome.RECONCILED


async def test_image_only_record_cannot_be_proved_absent_by_listing():
    repo = InMemoryStateRepository()
    record = await ambiguous_record(repo)
    record.link = None
    record.image_url_used = "https://example.org/original.jpg"
    await repo.save_record(record)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"items": [], "bookmark": None})
        ),
        base_url="https://api.test/v5",
    ) as http:
        result = await AmbiguousWriteReconciler(
            HttpPinterestClient(settings(), client=http), repo
        ).reconcile_record(record)
    assert result.outcome == ReconciliationOutcome.MANUAL_REVIEW_REQUIRED
    assert record.state == PublicationState.AMBIGUOUS


@pytest.mark.parametrize("kind", ["pins", "boards"])
async def test_missing_bookmark_does_not_establish_exhaustion(kind):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"items": []})),
        base_url="https://api.test/v5",
    ) as http:
        client = HttpPinterestClient(settings(), client=http)
        with pytest.raises(PinterestError):
            if kind == "pins":
                await client.list_board_pins("5")
            else:
                await client.list_boards()


@pytest.mark.parametrize("payload", [{}, {"title": "bad"}, {"id": "1", "title": {"bad": "shape"}}])
async def test_malformed_get_pin_cannot_prove_absence(payload):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        base_url="https://api.test/v5",
    ) as http:
        with pytest.raises(PinterestError):
            await HttpPinterestClient(settings(), client=http).get_pin("1")


async def test_incomplete_board_listing_prevents_creation():
    config = BoardsConfiguration.model_validate(
        {"boards": [{"board_key": "test", "board_name": "Test"}]}
    )
    sent = []

    def handler(request):
        sent.append(request)
        if len(sent) > 10:
            raise AssertionError("board listing exceeded its default page budget")
        return httpx.Response(200, json={"items": [], "bookmark": f"page-{len(sent)}"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://api.test/v5",
    ) as http:
        with pytest.raises(PinterestError):
            await sync_board_ids(
                config, HttpPinterestClient(settings(), client=http), create_missing=True
            )
    assert len(sent) == 10
    assert all(request.method == "GET" for request in sent)
    assert config.boards[0].board_id is None
