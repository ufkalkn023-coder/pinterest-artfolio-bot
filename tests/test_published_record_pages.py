from datetime import UTC, datetime

import pytest

from pinterest_art_bot.domain.publication import PublicationRecord, PublicationState
from pinterest_art_bot.state.repository import InMemoryStateRepository
from pinterest_art_bot.state.sqlite import SqliteStateRepository


@pytest.mark.parametrize("factory", [InMemoryStateRepository, SqliteStateRepository])
async def test_published_record_pages_use_stable_descending_cursor(factory):
    state = factory()
    older = PublicationRecord(
        artwork_canonical_id="museum:a",
        state=PublicationState.PUBLISHED,
        published_at=datetime(2026, 10, 1, tzinfo=UTC),
    )
    newest = PublicationRecord(
        artwork_canonical_id="museum:c",
        state=PublicationState.PUBLISHED,
        published_at=datetime(2026, 10, 2, tzinfo=UTC),
    )
    tie = PublicationRecord(
        artwork_canonical_id="museum:b",
        state=PublicationState.PUBLISHED,
        published_at=datetime(2026, 10, 2, tzinfo=UTC),
    )
    await state.save_record(older)
    await state.save_record(newest)
    await state.save_record(tie)

    first_page = await state.list_published_records(limit=2)
    assert [record.artwork_canonical_id for record in first_page] == ["museum:c", "museum:b"]
    cursor = ((first_page[-1].published_at or first_page[-1].updated_at).isoformat(), "museum:b")
    second_page = await state.list_published_records(limit=2, before=cursor)
    assert [record.artwork_canonical_id for record in second_page] == ["museum:a"]
    close = getattr(state, "close", None)
    if close:
        close()
