from datetime import UTC, date, datetime

import pytest

from pinterest_art_bot.analytics.ingestion import AnalyticsIngestor
from pinterest_art_bot.analytics.models import PinMetricSnapshot
from pinterest_art_bot.domain.publication import BoardTarget, PublicationRecord, PublicationState
from pinterest_art_bot.state.repository import InMemoryStateRepository
from pinterest_art_bot.state.sqlite import SqliteStateRepository


class AnalyticsClient:
    def __init__(self, response: dict[str, object]) -> None:
        self.response = response
        self.calls: list[tuple[str, date, date]] = []

    async def get_pin_analytics(self, pin_id: str, start: date, end: date) -> dict[str, object]:
        self.calls.append((pin_id, start, end))
        return self.response


@pytest.mark.asyncio
async def test_ingestion_maps_published_pin_and_persists_idempotent_snapshot() -> None:
    state = InMemoryStateRepository()
    await state.save_record(
        PublicationRecord(
            artwork_canonical_id="met:42",
            state=PublicationState.PUBLISHED,
            pin_id="pin-42",
            board_target=BoardTarget(board_key="baroque", board_name="Baroque", board_id="7"),
        )
    )
    client = AnalyticsClient({"all": {"summary_metrics": {"IMPRESSION": 100, "SAVE": 12}}})
    ingestor = AnalyticsIngestor(client, state, clock=lambda: datetime(2026, 10, 2, tzinfo=UTC))

    first = await ingestor.ingest(date(2026, 9, 1), date(2026, 9, 30), record_budget=10)
    second = await ingestor.ingest(date(2026, 9, 1), date(2026, 9, 30), record_budget=10)
    snapshots = await state.metric_snapshots("met:42")

    assert first.saved == second.saved == 1
    assert client.calls == [("pin-42", date(2026, 9, 1), date(2026, 9, 30))] * 2
    assert len(snapshots) == 1
    snapshot = PinMetricSnapshot.model_validate(snapshots[0])
    assert snapshot.impressions == 100
    assert snapshot.saves == 12
    assert snapshot.board_id == "7"
    assert snapshot.provenance == "pinterest_pin_analytics"


@pytest.mark.asyncio
async def test_ingestion_skips_malformed_metrics_and_reports_budget_partial() -> None:
    state = InMemoryStateRepository()
    for i in range(2):
        await state.save_record(
            PublicationRecord(
                artwork_canonical_id=f"met:{i}", state=PublicationState.PUBLISHED, pin_id=f"pin-{i}"
            )
        )
    client = AnalyticsClient({"all": {"summary_metrics": {"IMPRESSION": "bad"}}})
    ingestor = AnalyticsIngestor(client, state)

    report = await ingestor.ingest(date(2026, 9, 1), date(2026, 9, 30), record_budget=1)

    assert report.skipped_malformed == 1
    assert report.partial is True
    assert report.unprocessed_records == 1
    assert await state.metric_snapshots("met:0") == []


@pytest.mark.asyncio
async def test_ingestion_requires_finite_ordered_window() -> None:
    ingestor = AnalyticsIngestor(AnalyticsClient({}), InMemoryStateRepository())

    with pytest.raises(ValueError, match="interval"):
        await ingestor.ingest(date(2026, 10, 2), date(2026, 10, 1), record_budget=1)

    with pytest.raises(ValueError, match="90"):
        await ingestor.ingest(date(2026, 7, 1), date(2026, 10, 2), record_budget=1)


@pytest.mark.asyncio
async def test_ingestion_reports_published_record_without_pin_as_partial() -> None:
    state = InMemoryStateRepository()
    await state.save_record(
        PublicationRecord(artwork_canonical_id="met:missing", state=PublicationState.PUBLISHED)
    )
    report = await AnalyticsIngestor(AnalyticsClient({}), state).ingest(
        date(2026, 9, 1), date(2026, 9, 30), record_budget=1
    )

    assert report.skipped_no_pin == 1
    assert report.partial is True


@pytest.mark.asyncio
async def test_ingestion_cursor_advances_to_next_published_record() -> None:
    state = InMemoryStateRepository()
    for artwork_id in ("met:1", "met:2"):
        await state.save_record(
            PublicationRecord(
                artwork_canonical_id=artwork_id,
                state=PublicationState.PUBLISHED,
                pin_id=artwork_id,
                published_at=datetime(2026, 9, 1, tzinfo=UTC),
            )
        )
    client = AnalyticsClient({})
    ingestor = AnalyticsIngestor(client, state)

    first = await ingestor.ingest(date(2026, 9, 1), date(2026, 9, 30), record_budget=1)
    second = await ingestor.ingest(
        date(2026, 9, 1), date(2026, 9, 30), record_budget=1, cursor=first.next_cursor
    )

    assert first.has_more is True
    assert second.has_more is False
    assert len(client.calls) == 2
    assert client.calls[0][0] != client.calls[1][0]


@pytest.mark.asyncio
async def test_ingestion_persists_through_sqlite_snapshot_boundary(tmp_path) -> None:
    state = SqliteStateRepository(tmp_path / "analytics.db")
    await state.save_record(
        PublicationRecord(
            artwork_canonical_id="met:sqlite",
            state=PublicationState.PUBLISHED,
            pin_id="pin-sqlite",
        )
    )
    ingestor = AnalyticsIngestor(
        AnalyticsClient({"all": {"summary_metrics": {"IMPRESSION": 30}}}), state
    )

    report = await ingestor.ingest(date(2026, 9, 1), date(2026, 9, 30), record_budget=1)
    stored = await state.metric_snapshots("met:sqlite")
    state.close()

    assert report.saved == 1
    assert len(stored) == 1
    assert stored[0]["impressions"] == 30
    assert stored[0]["saves"] is None
