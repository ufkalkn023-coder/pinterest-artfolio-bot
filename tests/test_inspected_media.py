import pytest

from pinterest_art_bot.boards.config import default_boards_config
from pinterest_art_bot.media.preparation import ImagePreparer, MediaMode
from pinterest_art_bot.pinterest.client import StubPinterestClient
from pinterest_art_bot.pinterest.models import CreatePinRequest
from pinterest_art_bot.pipeline.publication import PublicationService
from pinterest_art_bot.state.repository import InMemoryStateRepository


def service(preparer):
    return PublicationService(
        client=StubPinterestClient(),
        state_repo=InMemoryStateRepository(),
        boards_config=default_boards_config(),
        preparer=preparer,
        require_inspected_bytes=True,
    )


@pytest.mark.parametrize("preparer", [None, ImagePreparer(mode=MediaMode.URL)])
def test_visual_publish_never_falls_back_to_museum_url(preparer, test_image_bytes):
    request = CreatePinRequest(
        board_id="test",
        title="Art",
        description="Art",
        media_source_url="https://example.test/art.jpg",
    )
    with pytest.raises(ValueError, match="inspected"):
        service(preparer)._attach_media(request, test_image_bytes)


def test_visual_publish_preparation_failure_cannot_fall_back(monkeypatch, test_image_bytes):
    preparer = ImagePreparer(mode=MediaMode.BASE64)
    monkeypatch.setattr(preparer, "prepare", lambda *a, **kw: None)
    request = CreatePinRequest(
        board_id="test",
        title="Art",
        description="Art",
        media_source_url="https://example.test/art.jpg",
    )
    with pytest.raises(ValueError, match="inspected"):
        service(preparer)._attach_media(request, test_image_bytes)


def test_visual_publish_uploads_owned_bytes(test_image_bytes):
    request = CreatePinRequest(
        board_id="test",
        title="Art",
        description="Art",
        media_source_url="https://example.test/art.jpg",
    )
    service(ImagePreparer(mode=MediaMode.BASE64))._attach_media(request, test_image_bytes)
    assert request.media_source_url is None
    assert request.media_base64
