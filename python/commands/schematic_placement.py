"""Autoplace PCB footprints at scaled schematic coordinates.

Reads every placed symbol's position from a ``.kicad_sch`` and writes the
matching footprint's position on the ``.kicad_pcb``. The tool is DESTRUCTIVE: a
run re-places *every* matched footprint, discarding whatever position it had, so
the board is only touched when the caller passes ``confirm=true`` (otherwise a
preview of the target positions is returned).

Coordinate mapping
------------------
KiCad stores schematic coordinates in millimetres, but engineers lay schematics
out in mils (1/1000 inch) and think in them. The default scaling unit is 1/100
of a schematic mil, so::

    pcb_mm = schematic_mils * scale / 100
           = schematic_mm   * scale / 2.54

A symbol at 5500 mils (139.7 mm) therefore lands at 55 mm on the PCB with the
default ``scale=1``; ``scale=2`` doubles that to 110 mm, ``scale=0.5`` halves it
to 27.5 mm.

The module holds only pure helpers (no board/interface reference) so it imports
without pcbnew/KiCad installed; the interface wires it into the two backends.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger("kicad_interface")

# 1 mil = 0.0254 mm.
MM_PER_MIL = 0.0254
MILS_PER_MM = 1.0 / MM_PER_MIL

# The default "scaling unit" is 1/100 of a schematic mil (5500 mils -> 55 mm).
SCALE_UNIT_DIVISOR = 100.0
DEFAULT_SCALE = 1.0


def schematic_mm_to_pcb_mm(
    x_mm: float,
    y_mm: float,
    scale: float = DEFAULT_SCALE,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
) -> tuple[float, float]:
    """Map a schematic coordinate (mm, as KiCad stores it) to PCB millimetres.

    ``pcb_mm = schematic_mils * scale / 100 + offset`` where the schematic
    coordinate is first read in mils. With ``scale=1`` a schematic coordinate of
    139.7 mm (= 5500 mils) lands at 55.0 mm.
    """
    factor = (scale / SCALE_UNIT_DIVISOR) * MILS_PER_MM  # == scale / 2.54
    return (x_mm * factor + offset_x, y_mm * factor + offset_y)


def _coerce_float(value: Any, default: float) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _ref_list(value: Any) -> Optional[Set[str]]:
    """Normalize an include/exclude reference list to a set (or None)."""
    if value is None:
        return None
    if isinstance(value, str):
        return {value}
    try:
        return {str(item) for item in value}
    except TypeError:
        return None


def resolve_schematic_path(params: Dict[str, Any]) -> Optional[str]:
    """Schematic path from ``schematicPath``, else derived from ``boardPath``."""
    schematic_path = params.get("schematicPath")
    if schematic_path:
        return str(schematic_path)
    board_path = params.get("boardPath") or params.get("pcbPath")
    if board_path:
        return str(Path(str(board_path)).with_suffix(".kicad_sch"))
    return None


def read_schematic_symbols(schematic_path: str) -> Dict[str, Dict[str, Any]]:
    """Return {reference: {x, y, rotation, footprint, libId}} for placed symbols.

    Virtual symbols are skipped: power/flag references start with ``#`` and
    unannotated references contain ``?``. A multi-unit part shares one reference;
    the first unit encountered wins, matching the rest of the schematic tools.
    """
    from commands.schematic import SchematicLoadError, SchematicManager

    schematic = SchematicManager.load_schematic(str(schematic_path))

    symbols: Dict[str, Dict[str, Any]] = {}
    for symbol in getattr(schematic, "symbol", []) or []:
        prop = getattr(symbol, "property", None)
        if prop is None or not hasattr(prop, "Reference"):
            continue
        ref = str(prop.Reference.value)
        if not ref or ref.startswith("_TEMPLATE"):
            continue
        if ref.startswith("#") or "?" in ref:
            continue
        if ref in symbols:  # first unit of a multi-unit part wins
            continue

        at = symbol.at.value if hasattr(symbol, "at") else [0, 0, 0]
        try:
            x = float(at[0])
            y = float(at[1])
            rotation = float(at[2]) if len(at) > 2 else 0.0
        except (TypeError, ValueError, IndexError):
            continue

        symbols[ref] = {
            "reference": ref,
            "x": x,
            "y": y,
            "rotation": rotation,
            "footprint": (
                prop.Footprint.value if hasattr(prop, "Footprint") else ""
            ),
            "libId": symbol.lib_id.value if hasattr(symbol, "lib_id") else "",
        }
    return symbols


def build_placement(
    params: Dict[str, Any],
    board_refs: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Compute the scaled target positions for every matched footprint.

    ``board_refs`` (references present on the board) is used only to report which
    schematic symbols have no footprint; when it is None every schematic symbol
    is treated as placeable.

    Returns ``{success, moves, count, factor, scale, ...}`` where ``moves`` is a
    map ``{reference: {x, y, unit, rotation?}}`` ready for a batch move. It never
    touches the board.
    """
    schematic_path = resolve_schematic_path(params)
    if not schematic_path:
        return {
            "success": False,
            "message": "schematicPath is required (or a boardPath to derive it from)",
        }
    if not Path(schematic_path).exists():
        return {
            "success": False,
            "message": f"Schematic not found: {schematic_path}",
        }

    scale = _coerce_float(params.get("scale"), DEFAULT_SCALE)
    offset_x = _coerce_float(params.get("offsetX"), 0.0)
    offset_y = _coerce_float(params.get("offsetY"), 0.0)
    copy_rotation = bool(params.get("copyRotation", False))
    grid_mm = params.get("grid_mm")
    grid = _coerce_float(grid_mm, 0.0) if grid_mm is not None else 0.0
    include_refs = _ref_list(params.get("includeRefs"))
    exclude_refs = _ref_list(params.get("excludeRefs"))

    try:
        symbols = read_schematic_symbols(schematic_path)
    except Exception as e:  # SchematicLoadError and friends
        return {
            "success": False,
            "message": f"Failed to read schematic: {e}",
            "schematicPath": schematic_path,
        }

    factor = (scale / SCALE_UNIT_DIVISOR) * MILS_PER_MM
    moves: Dict[str, Dict[str, Any]] = {}
    missing_on_board: List[str] = []
    skipped: List[str] = []

    for ref, sym in symbols.items():
        if include_refs is not None and ref not in include_refs:
            skipped.append(ref)
            continue
        if exclude_refs is not None and ref in exclude_refs:
            skipped.append(ref)
            continue
        if board_refs is not None and ref not in board_refs:
            missing_on_board.append(ref)
            continue

        x, y = schematic_mm_to_pcb_mm(sym["x"], sym["y"], scale, offset_x, offset_y)
        if grid > 0:
            x = round(x / grid) * grid
            y = round(y / grid) * grid
        spec: Dict[str, Any] = {"x": round(x, 4), "y": round(y, 4), "unit": "mm"}
        if copy_rotation:
            spec["rotation"] = sym["rotation"]
        moves[ref] = spec

    return {
        "success": True,
        "moves": moves,
        "count": len(moves),
        "symbolCount": len(symbols),
        "scale": scale,
        "factor": factor,
        "offsetX": offset_x,
        "offsetY": offset_y,
        "missingOnBoard": sorted(missing_on_board),
        "skipped": sorted(skipped),
        "schematicPath": schematic_path,
    }
