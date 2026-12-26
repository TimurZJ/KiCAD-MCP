"""Tests for autoplace_from_schematic (commands/schematic_placement.py).

The coordinate mapping is the contract: a schematic coordinate is read in mils
and the PCB position is ``schematic_mils * scale / 100``, so the default scale=1
puts 5500 mils (139.7 mm) at 55 mm on the board.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import schematic_placement as sp  # noqa: E402

pytestmark = pytest.mark.unit


def _fake_symbols():
    return {
        "R1": {
            "reference": "R1",
            "x": 139.7,
            "y": 27.94,
            "rotation": 90,
            "footprint": "Resistor_SMD:R_0603_1608Metric",
            "libId": "Device:R",
        },
        "U1": {
            "reference": "U1",
            "x": 254.0,
            "y": 254.0,
            "rotation": 0,
            "footprint": "",
            "libId": "MCU",
        },
    }


# --- coordinate mapping ------------------------------------------------------ #


def test_default_scale_maps_5500_mils_to_55mm():
    x, y = sp.schematic_mm_to_pcb_mm(139.7, 27.94, 1.0)
    assert x == pytest.approx(55.0)
    assert y == pytest.approx(11.0)


def test_scale_units_double_and_halve():
    x2, _ = sp.schematic_mm_to_pcb_mm(139.7, 0.0, 2.0)
    xh, _ = sp.schematic_mm_to_pcb_mm(139.7, 0.0, 0.5)
    assert x2 == pytest.approx(110.0)
    assert xh == pytest.approx(27.5)


def test_offsets_are_added():
    x, y = sp.schematic_mm_to_pcb_mm(139.7, 139.7, 1.0, 10.0, -5.0)
    assert x == pytest.approx(65.0)
    assert y == pytest.approx(50.0)


def test_resolve_schematic_path_prefers_explicit_then_board_sibling():
    assert sp.resolve_schematic_path({"schematicPath": "/a/b.kicad_sch"}) == "/a/b.kicad_sch"
    derived = sp.resolve_schematic_path({"boardPath": "/x/y/board.kicad_pcb"})
    assert derived.endswith("board.kicad_sch")


# --- build_placement --------------------------------------------------------- #


def _schematic(tmp_path: Path) -> Path:
    sch = tmp_path / "b.kicad_sch"
    sch.write_text("(kicad_sch)", encoding="utf-8")
    return sch


def test_build_placement_maps_and_reports_missing(tmp_path):
    sch = _schematic(tmp_path)
    with patch.object(sp, "read_schematic_symbols", return_value=_fake_symbols()):
        plan = sp.build_placement({"schematicPath": str(sch)}, board_refs={"R1"})

    assert plan["success"] is True
    assert set(plan["moves"]) == {"R1"}
    assert plan["moves"]["R1"]["x"] == pytest.approx(55.0)
    assert plan["moves"]["R1"]["y"] == pytest.approx(11.0)
    assert plan["missingOnBoard"] == ["U1"]


def test_build_placement_requires_path():
    assert sp.build_placement({})["success"] is False


def test_build_placement_missing_schematic_file():
    assert sp.build_placement({"schematicPath": "/no/such.kicad_sch"})["success"] is False


def test_build_placement_exclude_and_copy_rotation(tmp_path):
    sch = _schematic(tmp_path)
    with patch.object(sp, "read_schematic_symbols", return_value=_fake_symbols()):
        plan = sp.build_placement(
            {"schematicPath": str(sch), "copyRotation": True, "excludeRefs": ["U1"]}
        )

    assert set(plan["moves"]) == {"R1"}
    assert plan["moves"]["R1"]["rotation"] == 90
    assert "U1" in plan["skipped"]


def test_build_placement_include_refs(tmp_path):
    sch = _schematic(tmp_path)
    with patch.object(sp, "read_schematic_symbols", return_value=_fake_symbols()):
        plan = sp.build_placement({"schematicPath": str(sch), "includeRefs": ["U1"]})

    assert set(plan["moves"]) == {"U1"}


# --- interface handlers ------------------------------------------------------ #


def _iface():
    import kicad_interface as ki

    iface = ki.KiCADInterface.__new__(ki.KiCADInterface)
    iface.board = None
    return iface


def test_handler_preview_leaves_the_board_alone(tmp_path):
    sch = _schematic(tmp_path)
    with patch.object(sp, "read_schematic_symbols", return_value=_fake_symbols()):
        result = _iface()._handle_autoplace_from_schematic({"schematicPath": str(sch)})

    assert result["success"] is True
    assert result["applied"] is False
    assert set(result["moves"]) == {"R1", "U1"}


def test_handler_apply_delegates_to_batch_move(tmp_path):
    sch = _schematic(tmp_path)
    iface = _iface()
    calls = {}

    def fake_batch_move(params):
        calls["params"] = params
        return {"success": True, "count": len(params["moves"]), "moved": [], "failed": []}

    iface._handle_batch_move_components = fake_batch_move  # type: ignore[assignment]

    with patch.object(sp, "read_schematic_symbols", return_value=_fake_symbols()):
        result = iface._handle_autoplace_from_schematic(
            {"schematicPath": str(sch), "confirm": True}
        )

    assert result["success"] is True
    assert result["applied"] is True
    assert result["count"] == 2
    assert calls["params"]["save"] is True
    assert set(calls["params"]["moves"]) == {"R1", "U1"}


def test_handler_counts_from_moved_when_count_absent(tmp_path):
    """The SWIG batch move returns ``moved`` with no ``count`` key."""
    sch = _schematic(tmp_path)
    iface = _iface()

    def fake_batch_move(params):
        return {
            "success": True,
            "moved": [{"reference": ref} for ref in params["moves"]],
            "saved": True,
        }

    iface._handle_batch_move_components = fake_batch_move  # type: ignore[assignment]

    with patch.object(sp, "read_schematic_symbols", return_value=_fake_symbols()):
        result = iface._handle_autoplace_from_schematic(
            {"schematicPath": str(sch), "confirm": True}
        )

    assert result["success"] is True
    assert result["count"] == 2
    assert "Autoplaced 2 component(s)" in result["message"]
