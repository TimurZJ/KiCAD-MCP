"""batch_move_schematic_components: move many symbols in one read/write.

The schematic this targets is label-driven: every pin has a short 2.54 mm
stub wire ending in a net label. A re-layout must therefore carry each pin's
stub and label along with the symbol, or the labels are left behind at the old
coordinate and the sheet stops being readable. These tests pin that behaviour
plus the parameter validation, using a minimal synthetic schematic (no KiCAD
install needed: conftest stubs pcbnew).
"""

from pathlib import Path
from typing import Any, Dict

import pytest
import sexpdata

from commands.schematic_handlers import SchematicHandlersMixin

pytestmark = pytest.mark.unit

HEADER = '(kicad_sch (version 20250114) (generator "eeschema")\n'
LIB_SYMBOLS = """  (lib_symbols
    (symbol "Device:R"
      (pin passive line (at 0 3.81 270) (length 1.27)
        (name "~" (effects (font (size 1.27 1.27))))
        (number "1" (effects (font (size 1.27 1.27)))))
      (pin passive line (at 0 -3.81 90) (length 1.27)
        (name "~" (effects (font (size 1.27 1.27))))
        (number "2" (effects (font (size 1.27 1.27)))))
    )
  )
"""
FOOTER = '  (sheet_instances (path "/" (page "1")))\n)\n'


def _symbol(ref: str, x: float, y: float) -> str:
    return (
        f'  (symbol (lib_id "Device:R") (at {x} {y} 0) (unit 1)\n'
        f'    (property "Reference" "{ref}" (at {x} {y} 0))\n'
        f'    (property "Value" "1k" (at {x} {y} 0))\n'
        f"  )\n"
    )


def _wire(x1: float, y1: float, x2: float, y2: float) -> str:
    return (
        f"  (wire (pts (xy {x1} {y1}) (xy {x2} {y2}))\n"
        f"    (stroke (width 0) (type default))\n"
        f'    (uuid "00000000-0000-0000-0000-0000000000aa"))\n'
    )


def _label(name: str, x: float, y: float) -> str:
    return f'  (label "{name}" (at {x} {y} 0) (effects (font (size 1.27 1.27))))\n'


def _schematic(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "move.kicad_sch"
    path.write_text(HEADER + LIB_SYMBOLS + body + FOOTER, encoding="utf-8")
    return path


def _batch(path: Path, moves: Any) -> Dict[str, Any]:
    return SchematicHandlersMixin._handle_batch_move_schematic_components(
        SchematicHandlersMixin(),
        {"schematicPath": str(path), "moves": moves},
    )


def _tree(path: Path) -> list:
    return sexpdata.loads(path.read_text(encoding="utf-8"))


def _at(tree: list, tag: str, name: str | None = None):
    """Every (at x y ...) of top-level items with ``tag`` (and Reference/name)."""
    out = []
    for item in tree:
        if not (isinstance(item, list) and item and str(item[0]) == tag):
            continue
        if name is not None:
            ref = None
            for sub in item[1:]:
                if isinstance(sub, list) and len(sub) >= 3 and str(sub[0]) == "property":
                    if str(sub[1]).strip('"') == "Reference":
                        ref = str(sub[2]).strip('"')
            if ref != name:
                continue
        for sub in item[1:]:
            if isinstance(sub, list) and sub and str(sub[0]) == "at":
                out.append((float(sub[1]), float(sub[2])))
    return out


def _wire_ends(tree: list):
    out = []
    for item in tree:
        if not (isinstance(item, list) and item and str(item[0]) == "wire"):
            continue
        for sub in item[1:]:
            if isinstance(sub, list) and sub and str(sub[0]) == "pts":
                pts = [(float(n[1]), float(n[2])) for n in sub[1:]]
                out.append(tuple(pts))
    return out


def _labels(tree: list):
    out = []
    for item in tree:
        if not (isinstance(item, list) and item and str(item[0]) == "label"):
            continue
        name = str(item[1]).strip('"')
        for sub in item[1:]:
            if isinstance(sub, list) and sub and str(sub[0]) == "at":
                out.append((name, float(sub[1]), float(sub[2])))
    return out


def test_move_carries_the_pin_stub_and_label(tmp_path):
    # R1 pin1 world = (100, 96.19); its stub runs up to a label at (100, 93.65).
    path = _schematic(
        tmp_path,
        _symbol("R1", 100, 100)
        + _wire(100, 96.19, 100, 93.65)
        + _label("NET1", 100, 93.65),
    )

    result = _batch(path, [{"reference": "R1", "x": 120, "y": 100}])

    assert result["success"] is True
    assert result["count"] == 1
    tree = _tree(path)
    assert _at(tree, "symbol", "R1") == [(120.0, 100.0)]
    assert _wire_ends(tree) == [((120.0, 96.19), (120.0, 93.65))]
    assert _labels(tree) == [("NET1", 120.0, 93.65)]


def test_other_symbols_are_left_untouched(tmp_path):
    path = _schematic(
        tmp_path,
        _symbol("R1", 100, 100)
        + _wire(100, 96.19, 100, 93.65)
        + _label("NET1", 100, 93.65)
        + _symbol("R2", 150, 100)
        + _wire(150, 96.19, 150, 93.65)
        + _label("NET2", 150, 93.65),
    )

    _batch(path, [{"reference": "R1", "x": 120, "y": 100}])

    tree = _tree(path)
    assert _at(tree, "symbol", "R2") == [(150.0, 100.0)]
    assert ("NET2", 150.0, 93.65) in _labels(tree)
    assert _at(tree, "symbol", "R1") == [(120.0, 100.0)]


def test_moves_accepts_a_map_of_reference_to_placement(tmp_path):
    path = _schematic(tmp_path, _symbol("R1", 100, 100))

    result = _batch(path, {"R1": {"x": 110, "y": 90}})

    assert result["success"] is True
    assert result["count"] == 1
    assert _at(_tree(path), "symbol", "R1") == [(110.0, 90.0)]


def test_unknown_reference_is_reported_not_written(tmp_path):
    path = _schematic(tmp_path, _symbol("R1", 100, 100))
    before = path.read_text(encoding="utf-8")

    result = _batch(path, [{"reference": "R9", "x": 10, "y": 10}])

    assert result["count"] == 0
    assert result["failed"] and result["failed"][0]["reference"] == "R9"
    assert _at(_tree(path), "symbol", "R1") == [(100.0, 100.0)]


def test_missing_parameters_are_refused(tmp_path):
    path = _schematic(tmp_path, _symbol("R1", 100, 100))

    assert _batch(path, [])["success"] is False
    empty = SchematicHandlersMixin._handle_batch_move_schematic_components(
        SchematicHandlersMixin(), {"moves": [{"reference": "R1", "x": 1, "y": 1}]}
    )
    assert empty["success"] is False
    assert "schematicPath" in empty["message"]
