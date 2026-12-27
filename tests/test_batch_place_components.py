"""batch_place_components: one JSON request -> many placed components.

Covers the shared ``expand_placements`` validator (explicit ``placements`` list
and ``circle`` ring generator) and the SWIG handler's per-entry dispatch with a
mocked board. The IPC handler consumes the same normalised placements.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands.component import (  # noqa: E402
    ComponentCommands,
    PlacementError,
    expand_placements,
)

pytestmark = pytest.mark.unit


# --- expand_placements ----------------------------------------------------


def test_explicit_placements_convert_units_and_defaults():
    pls = expand_placements(
        {
            "unit": "mm",
            "placements": [
                {
                    "reference": "R1",
                    "footprint": "Resistor_SMD:R_0805_2012Metric",
                    "x": 10,
                    "y": 20,
                },
                {
                    "reference": "R2",
                    "footprint": "Resistor_SMD:R_0805_2012Metric",
                    "x": 1,
                    "y": 1,
                    "rotation": 90,
                    "layer": "B.Cu",
                    "value": "10k",
                },
            ],
        }
    )
    assert len(pls) == 2
    a, b = pls
    assert (a["reference"], a["footprint"]) == ("R1", "Resistor_SMD:R_0805_2012Metric")
    assert (a["x_mm"], a["y_mm"]) == (10.0, 20.0)
    assert a["rotation"] == 0 and a["layer"] == "F.Cu"
    assert b["rotation"] == 90 and b["layer"] == "B.Cu" and b["value"] == "10k"


def test_circle_generator_positions_and_rotation():
    pls = expand_placements(
        {
            "circle": {
                "footprint": "Resistor_SMD:R_0805_2012Metric",
                "count": 4,
                "center": {"x": 100, "y": 100},
                "radius": 10,
                "angleStep": 90,
                "referencePrefix": "R",
            }
        }
    )
    assert [p["reference"] for p in pls] == ["R1", "R2", "R3", "R4"]
    assert pls[0]["x_mm"] == pytest.approx(110.0)
    assert pls[0]["y_mm"] == pytest.approx(100.0)
    assert pls[1]["x_mm"] == pytest.approx(100.0)
    assert pls[1]["y_mm"] == pytest.approx(110.0)
    assert pls[2]["x_mm"] == pytest.approx(90.0)
    assert pls[2]["y_mm"] == pytest.approx(100.0)
    assert pls[0]["rotation"] == pytest.approx(0)
    assert pls[1]["rotation"] == pytest.approx(90)


def test_circle_default_angle_step_and_rotation_offset():
    pls = expand_placements(
        {
            "circle": {
                "footprint": "F:F",
                "count": 12,
                "center": {"x": 0, "y": 0},
                "radius": 20,
                "rotationOffset": 90,
                "startNumber": 5,
            }
        }
    )
    assert len(pls) == 12
    assert pls[0]["reference"] == "R5"
    # default angleStep = 360/12 = 30; index 1 -> angle 30, + offset 90 = 120
    assert pls[1]["rotation"] == pytest.approx(120)
    # index 3 -> angle 90, + offset 90 = 180
    assert pls[3]["rotation"] == pytest.approx(180)


def test_explicit_list_and_circle_are_combined():
    pls = expand_placements(
        {
            "placements": [{"reference": "X1", "footprint": "F:F", "x": 0, "y": 0}],
            "circle": {"footprint": "F:F", "count": 2, "center": {"x": 0, "y": 0}, "radius": 5},
        }
    )
    assert len(pls) == 3


def test_validation_errors_are_user_facing():
    with pytest.raises(PlacementError):
        expand_placements({})  # nothing to place
    with pytest.raises(PlacementError):
        expand_placements(
            {
                "unit": "furlong",
                "placements": [{"reference": "R1", "footprint": "F:F", "x": 0, "y": 0}],
            }
        )
    with pytest.raises(PlacementError):
        expand_placements({"placements": [{"footprint": "F:F", "x": 0, "y": 0}]})
    with pytest.raises(PlacementError):
        expand_placements({"placements": [{"reference": "R1", "x": 0, "y": 0}]})
    with pytest.raises(PlacementError) as exc:
        expand_placements(
            {"circle": {"footprint": "F:F", "count": 0, "center": {"x": 0, "y": 0}, "radius": 1}}
        )
    assert "count" in str(exc.value)


# --- SWIG handler ---------------------------------------------------------


@pytest.mark.stub_pcbnew
def test_handler_places_each_entry_via_place_component():
    cmd = ComponentCommands(board=MagicMock())
    calls = []

    def fake_place(params):
        calls.append(params)
        return {"success": True, "component": {"reference": params["reference"]}}

    cmd.place_component = fake_place  # type: ignore[assignment]
    result = cmd.batch_place_components(
        {
            "circle": {
                "footprint": "Resistor_SMD:R_0805_2012Metric",
                "count": 12,
                "center": {"x": 100, "y": 100},
                "radius": 20,
                "angleStep": 30,
            }
        }
    )
    assert result["success"] is True
    assert result["count"] == 12
    assert len(calls) == 12
    assert calls[0]["componentId"] == "Resistor_SMD:R_0805_2012Metric"
    assert calls[0]["position"]["x"] == pytest.approx(120.0)
    assert calls[0]["position"]["y"] == pytest.approx(100.0)
    assert calls[0]["position"]["unit"] == "mm"
    assert result["failed"] == []


@pytest.mark.stub_pcbnew
def test_handler_reports_per_entry_failures():
    cmd = ComponentCommands(board=MagicMock())

    def fake_place(params):
        if params["reference"] == "R2":
            return {"success": False, "message": "nope"}
        return {"success": True, "component": {"reference": params["reference"]}}

    cmd.place_component = fake_place  # type: ignore[assignment]
    result = cmd.batch_place_components(
        {
            "placements": [
                {"reference": "R1", "footprint": "F:F", "x": 0, "y": 0},
                {"reference": "R2", "footprint": "F:F", "x": 1, "y": 0},
            ]
        }
    )
    assert result["success"] is False
    assert result["count"] == 1
    assert result["failed"][0]["reference"] == "R2"


@pytest.mark.stub_pcbnew
def test_handler_requires_a_board():
    result = ComponentCommands(board=None).batch_place_components(
        {"circle": {"footprint": "F:F", "count": 1, "center": {"x": 0, "y": 0}, "radius": 1}}
    )
    assert result["success"] is False
