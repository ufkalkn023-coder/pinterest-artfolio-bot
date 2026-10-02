from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from pinterest_art_bot.analytics.models import PinMetricSnapshot
from pinterest_art_bot.domain.artfolio import SharedArtworkSnapshot
from pinterest_art_bot.domain.artwork import ArtworkIdentity
from pinterest_art_bot.domain.movement import MovementClassification
from pinterest_art_bot.domain.publication import BoardTarget, PublicationState


def test_metric_snapshot_preserves_missing_metrics_as_none() -> None:
    snapshot = PinMetricSnapshot(
        pin_id="pin-1",
        artwork_id="met:123",
        interval_start=date(2026, 10, 1),
        interval_end=date(2026, 10, 2),
        observed_at=datetime(2026, 10, 2, 12, tzinfo=UTC),
        impressions=0,
        saves=None,
        pin_clicks=3,
        outbound_clicks=None,
    )

    assert snapshot.impressions == 0
    assert snapshot.saves is None


@pytest.mark.parametrize(
    "changes",
    [
        {"impressions": -1},
        {"interval_start": date(2026, 10, 3)},
        {"observed_at": datetime(2026, 10, 2, 12)},
        {"unexpected": "field"},
    ],
)
def test_metric_snapshot_rejects_malformed_contract(changes: dict[str, object]) -> None:
    values: dict[str, object] = {
        "pin_id": "pin-1",
        "artwork_id": "met:123",
        "interval_start": date(2026, 10, 1),
        "interval_end": date(2026, 10, 2),
        "observed_at": datetime(2026, 10, 2, 12, tzinfo=UTC),
    }
    values.update(changes)

    with pytest.raises(ValidationError):
        PinMetricSnapshot.model_validate(values)


def test_metric_snapshot_is_frozen() -> None:
    snapshot = PinMetricSnapshot(
        pin_id="pin-1",
        artwork_id="met:123",
        interval_start=date(2026, 10, 1),
        interval_end=date(2026, 10, 2),
        observed_at=datetime(2026, 10, 2, 12, tzinfo=UTC),
    )

    with pytest.raises(ValidationError):
        snapshot.impressions = 10  # type: ignore[misc]


def test_artwork_snapshot_validates_hash_formats_and_freezes_contract() -> None:
    snapshot = SharedArtworkSnapshot(
        identity=ArtworkIdentity(source="met", source_object_id="123"),
        image_sha256="a" * 64,
        image_perceptual_hash="b" * 16,
        classification=MovementClassification(),
        board=BoardTarget(board_key="baroque", board_name="Baroque"),
        publication_state=PublicationState.PLANNED,
    )

    assert snapshot.identity.canonical_id == "met:123"
    with pytest.raises(ValidationError):
        SharedArtworkSnapshot(
            identity=snapshot.identity,
            image_sha256="not-a-sha256",
            classification=snapshot.classification,
            board=snapshot.board,
            publication_state=snapshot.publication_state,
        )
