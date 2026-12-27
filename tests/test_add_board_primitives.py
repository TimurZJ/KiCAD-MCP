"""add_board_primitives: batch primitive drawing on a PCB layer.

The tool validates and unit-converts its whole batch once
(``normalize_primitives``) and hands the result to either the SWIG (pcbnew) or
the IPC (kipy) back end, so both draw from identical, already-checked geometry.
These tests pin the validation contract and the SWIG drawing path (with a mocked
board); the IPC path consumes the same normalised spec.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands.board.primitives import (  # noqa: E402
    MAX_STROKE_MM,
    MIN_STROKE_MM,
    BoardPrimitiveCommands,
    PrimitiveError,
    normalize_primitives,
)

pytestmark = pytest.mark.unit


def _board(layer_id=0):
    board = MagicMock()
    board.GetLayerID.return_value = layer_id
    return board


# --- validation / unit conversion ----------------------------------------


def test_normalize_converts_units_and_defaults_width():
    spec = normalize_primitives(
        {
            "layer": "F.SilkS",
            "unit": "mm",
            "primitives": [
                {"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 10, "y": 0}},
            ],
        }
    )
    assert spec["layer"] == "F.SilkS"
    prim = spec["primitives"][0]
    assert prim["type"] == "line"
    assert prim["stroke_mm"] == MIN_STROKE_MM
    assert prim["start_mm"] == (0.0, 0.0)
    assert prim["end_mm"] == (10.0, 0.0)


def test_normalize_mil_unit_is_scaled_to_mm():
    spec = normalize_primitives(
        {
            "layer": "F.SilkS",
            "unit": "mil",
            "primitives": [
                {"type": "circle", "center": {"x": 1000, "y": 0}, "radius": 100},
            ],
        }
    )
    prim = spec["primitives"][0]
    assert prim["center_mm"] == pytest.approx((25.4, 0.0))
    assert prim["radius_mm"] == pytest.approx(2.54)


def test_normalize_rect_from_topleft_and_from_center():
    spec = normalize_primitives(
        {
            "layer": "F.Fab",
            "primitives": [
                {"type": "rect", "x": 1, "y": 2, "width": 4, "height": 6, "strokeWidth": 0.3},
                {"type": "rectangle", "center": {"x": 10, "y": 10}, "width": 2, "height": 2},
            ],
        }
    )
    a, b = spec["primitives"]
    assert a["type"] == "rect"
    assert a["corner_mm"] == (1.0, 2.0)
    assert (a["width_mm"], a["height_mm"]) == (4.0, 6.0)
    assert a["stroke_mm"] == 0.3
    assert b["corner_mm"] == (9.0, 9.0)


def test_normalize_polygon_is_closed_and_polyline_is_open():
    spec = normalize_primitives(
        {
            "layer": "F.SilkS",
            "primitives": [
                {"type": "polyline", "points": [{"x": 0, "y": 0}, {"x": 1, "y": 0}]},
                {
                    "type": "polygon",
                    "points": [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}],
                },
            ],
        }
    )
    assert spec["primitives"][0]["type"] == "poly"
    assert spec["primitives"][0]["closed"] is False
    assert spec["primitives"][1]["closed"] is True


def test_stroke_width_bounds_are_enforced():
    with pytest.raises(PrimitiveError):
        normalize_primitives(
            {
                "layer": "F.SilkS",
                "primitives": [
                    {
                        "type": "line",
                        "start": {"x": 0, "y": 0},
                        "end": {"x": 1, "y": 1},
                        "strokeWidth": MIN_STROKE_MM / 2,
                    }
                ],
            }
        )
    with pytest.raises(PrimitiveError):
        normalize_primitives(
            {
                "layer": "F.SilkS",
                "width": MAX_STROKE_MM + 1,
                "primitives": [
                    {"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 1, "y": 1}}
                ],
            }
        )


def test_invalid_primitive_names_its_index():
    with pytest.raises(PrimitiveError) as exc:
        normalize_primitives(
            {
                "layer": "F.SilkS",
                "primitives": [
                    {"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 1, "y": 1}},
                    {"type": "blob"},
                ],
            }
        )
    assert "primitives[1]" in str(exc.value)


def test_missing_layer_and_unknown_unit_are_rejected():
    with pytest.raises(PrimitiveError):
        normalize_primitives(
            {"primitives": [{"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 1, "y": 1}}]}
        )
    with pytest.raises(PrimitiveError):
        normalize_primitives(
            {
                "layer": "F.SilkS",
                "unit": "furlong",
                "primitives": [
                    {"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 1, "y": 1}}
                ],
            }
        )


def test_layer_alias_resolution_accepts_legacy_and_kicad10_names():
    """KiCad 10 renamed default layers; both spellings must resolve."""
    from commands.board.primitives import resolve_swig_layer_id

    # A KiCad 10 board: only the new spelling exists.
    modern = MagicMock()
    modern.GetLayerID.side_effect = lambda n: 5 if n == "F.Silkscreen" else -1
    modern.GetLayerName.side_effect = lambda i: "F.Silkscreen" if i == 5 else ""
    assert resolve_swig_layer_id(modern, "F.Silkscreen") == 5
    assert resolve_swig_layer_id(modern, "F.SilkS") == 5  # legacy alias
    assert resolve_swig_layer_id(modern, "Bogus.Layer") == -1

    # A legacy board: only the old spelling exists.
    legacy = MagicMock()
    legacy.GetLayerID.side_effect = lambda n: 5 if n == "F.SilkS" else -1
    legacy.GetLayerName.side_effect = lambda i: "F.SilkS" if i == 5 else ""
    assert resolve_swig_layer_id(legacy, "F.Silkscreen") == 5  # modern alias


# --- SWIG handler --------------------------------------------------------


@pytest.mark.stub_pcbnew
def test_handler_draws_every_primitive_and_reports_the_count():
    board = _board(layer_id=7)
    result = BoardPrimitiveCommands(board=board).add_board_primitives(
        {
            "layer": "F.SilkS",
            "width": 0.2,
            "primitives": [
                {"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 5, "y": 0}},
                {"type": "rect", "x": 0, "y": 0, "width": 2, "height": 2},
                {"type": "circle", "center": {"x": 5, "y": 5}, "radius": 1},
                {
                    "type": "arc",
                    "center": {"x": 0, "y": 0},
                    "radius": 2,
                    "start_angle": 0,
                    "end_angle": 90,
                },
                {
                    "type": "polyline",
                    "points": [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}],
                },
            ],
        }
    )
    assert result["success"] is True
    assert result["layer"] == "F.SilkS"
    # 1 line + 1 rect + 1 circle + 1 arc + 2 polyline segments = 6 items.
    assert result["count"] == 6
    assert board.Add.call_count == 6
    board.GetLayerID.assert_called_once_with("F.SilkS")


@pytest.mark.stub_pcbnew
def test_handler_rejects_an_unknown_layer_without_drawing():
    board = _board(layer_id=-1)
    result = BoardPrimitiveCommands(board=board).add_board_primitives(
        {
            "layer": "Nope.Layer",
            "primitives": [{"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 1, "y": 0}}],
        }
    )
    assert result["success"] is False
    assert "layer" in result["message"].lower()
    board.Add.assert_not_called()


@pytest.mark.stub_pcbnew
def test_handler_reports_validation_error_without_drawing():
    board = _board()
    result = BoardPrimitiveCommands(board=board).add_board_primitives(
        {"layer": "F.SilkS", "primitives": [{"type": "blob"}]}
    )
    assert result["success"] is False
    assert "primitives[0]" in result["message"]
    board.Add.assert_not_called()


@pytest.mark.stub_pcbnew
def test_handler_requires_a_loaded_board():
    result = BoardPrimitiveCommands(board=None).add_board_primitives(
        {"layer": "F.SilkS", "primitives": []}
    )
    assert result["success"] is False
