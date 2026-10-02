import pytest

from pinterest_art_bot.boards.config import (
    BoardConfig,
    BoardsConfiguration,
    _parse_config,
    default_boards_config,
)
from pinterest_art_bot.domain.movement import ArtMovement


def test_unknown_movement_in_yaml_is_rejected():
    with pytest.raises(ValueError, match="unknown movement"):
        _parse_config({"boards": {"new": {"movements": ["impressionisim"]}}})


def test_duplicate_board_keys_are_rejected():
    boards = default_boards_config().boards
    with pytest.raises(ValueError, match="board key"):
        BoardsConfiguration(boards=[boards[0], boards[0]])


def test_duplicate_movement_mapping_is_rejected():
    board = BoardConfig(board_key="one", board_name="One", movements=[ArtMovement.BAROQUE])
    duplicate = BoardConfig(board_key="two", board_name="Two", movements=[ArtMovement.BAROQUE])
    with pytest.raises(ValueError, match="multiple boards"):
        BoardsConfiguration(boards=[board, duplicate])


def test_enabled_unclassified_mapping_is_rejected():
    board = BoardConfig(
        board_key="unknown", board_name="Unknown", movements=[ArtMovement.UNCLASSIFIED]
    )
    with pytest.raises(ValueError, match="unclassified"):
        BoardsConfiguration(boards=[board])


def test_existing_default_taxonomy_remains_valid():
    assert default_boards_config().get_board_for_movement(ArtMovement.BAROQUE) is not None


def test_high_label_cannot_override_low_numeric_confidence():
    from pinterest_art_bot.boards.router import BoardRouter
    from pinterest_art_bot.domain.movement import (
        ArtMovement,
        ConfidenceLevel,
        MovementClassification,
    )

    result = BoardRouter().route(
        MovementClassification(
            primary_movement=ArtMovement.BAROQUE,
            confidence=0.2,
            confidence_level=ConfidenceLevel.HIGH,
        )
    )
    assert result.routed is False
