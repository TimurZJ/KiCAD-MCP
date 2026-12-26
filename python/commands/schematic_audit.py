"""Schematic structural audit helpers used by the batch authoring commands.

Three things the batch tools need but the plain connectivity layer does not give:

  * ``parse_pin_index``   -- resolve every pin number/name/type/unit from the
    schematic's *embedded* ``(lib_symbols ...)`` block, so a pin is looked up on
    the exact symbol variant placed on the sheet (74HC374's interleaved pins
    vs. 74HC574's sequential ones), not on whatever the current global library
    happens to contain.
  * ``paper_bounds``      -- the sheet extents implied by ``(paper "A2")``.
  * ``audit_schematic``   -- AABB collision check (reusing ``collision_detect``),
    a 50-mil grid check on symbol anchors, and a sheet-bounds check, returned as
    ``{"collisions": [...], "off_grid": [...], "out_of_bounds": [...]}``.

Everything here is read-only; callers decide what to do with the findings.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from commands.collision_detect import (
    _extract_blocks,
    _parse_lib_symbols,
    _transform_box,
    detect_schematic_collisions,
)

_GRID = 1.27  # 50-mil KiCad schematic grid (mm)

# Landscape width x height in mm, as KiCad stores them in (paper "<size>").
_PAPER_MM: Dict[str, Tuple[float, float]] = {
    "A5": (210.0, 148.0),
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
    "A1": (841.0, 594.0),
    "A0": (1189.0, 841.0),
    "A": (279.4, 215.9),
    "B": (431.8, 279.4),
    "C": (558.8, 431.8),
    "D": (863.6, 558.8),
    "E": (1117.6, 863.6),
    "USLetter": (279.4, 215.9),
    "USLegal": (355.6, 215.9),
    "USLedger": (431.8, 279.4),
}


def parse_pin_index(text: str) -> Dict[str, Any]:
    """Return pin/unit metadata from the embedded ``(lib_symbols ...)`` block.

    Shape::

        {
          "pins":  {(lib_id, pin_number): {"name","type","unit"}},
          "units": {lib_id: sorted[unit, ...]},
          "power_unit": {lib_id: unit | None},   # unit whose pins are all power_in
        }

    Pin ``type`` is the electrical type token (``input``, ``output``,
    ``bidirectional``, ``power_in``, ``power_out``, ``passive``, ``tri_state``,
    ``open_collector``, ``open_emitter``, ``unspecified``, ``free``,
    ``no_connect``).  ``unit`` is 0 when the symbol is single-unit.
    """
    pins: Dict[Tuple[str, str], Dict[str, Any]] = {}
    units: Dict[str, set] = {}
    power_unit: Dict[str, Optional[int]] = {}

    lib_secs = _extract_blocks(text, "lib_symbols")
    if not lib_secs:
        return {"pins": pins, "units": units, "power_unit": power_unit}

    for parent in _extract_blocks(lib_secs[0][len("(lib_symbols") :], "symbol"):
        m_name = re.match(r'\(symbol\s+"([^"]+)"', parent)
        if not m_name:
            continue
        lib_id = m_name.group(1)
        short = lib_id.split(":", 1)[-1]
        unit_pin_types: Dict[int, List[str]] = {}
        for sb in _extract_blocks(parent[len(m_name.group(0)) :], "symbol"):
            sm = re.match(r'\(symbol\s+"([^"]+)"', sb)
            if not sm:
                continue
            um = re.match(rf"^{re.escape(short)}_(\d+)_(\d+)$", sm.group(1))
            unit = int(um.group(1)) if um else 0
            for pb in _extract_blocks(sb, "pin"):
                tm = re.match(r"\(pin\s+(\S+)", pb)
                nm = re.search(r'\(name\s+"([^"]*)"', pb)
                num = re.search(r'\(number\s+"([^"]*)"', pb)
                if not (tm and num):
                    continue
                ptype = tm.group(1)
                pins[(lib_id, num.group(1))] = {
                    "name": nm.group(1) if nm else "",
                    "type": ptype,
                    "unit": unit,
                }
                units.setdefault(lib_id, set()).add(unit)
                unit_pin_types.setdefault(unit, []).append(ptype)

        # A "power unit" is one whose every pin is a power_in pin. For 74HC04
        # that is unit 7 (GND/VCC); for single-unit symbols there is none.
        pu: Optional[int] = None
        for unit, types in unit_pin_types.items():
            if unit and types and all(t == "power_in" for t in types):
                pu = unit
                break
        power_unit[lib_id] = pu

    return {"pins": pins, "units": units, "power_unit": power_unit}


def ref_lib_ids(text: str) -> Dict[str, str]:
    """Map each placed symbol's Reference -> its lib_id (from embedded blocks)."""
    out: Dict[str, str] = {}
    for blk in _extract_blocks(text, "symbol"):
        if "(lib_id " not in blk:
            continue
        m_id = re.search(r'\(lib_id\s+"([^"]+)"\)', blk)
        m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        if m_id and m_ref:
            out.setdefault(m_ref.group(1), m_id.group(1))
    return out


def pin_type(index: Dict[str, Any], ref_libs: Dict[str, str], ref: str, pin: str) -> Optional[str]:
    """Electrical type of ``ref.pin`` from the embedded symbol, or None if unknown."""
    lib = ref_libs.get(ref)
    if not lib:
        return None
    entry = index.get("pins", {}).get((lib, str(pin)))
    return entry["type"] if entry else None


def pin_unit(index: Dict[str, Any], ref_libs: Dict[str, str], ref: str, pin: str) -> Optional[int]:
    """Unit number that owns ``ref.pin`` (0 for single-unit), or None if unknown."""
    lib = ref_libs.get(ref)
    if not lib:
        return None
    entry = index.get("pins", {}).get((lib, str(pin)))
    return entry["unit"] if entry else None


def placed_units_by_ref(text: str) -> Dict[str, set]:
    """Map each placed Reference -> the set of unit numbers present on the sheet."""
    out: Dict[str, set] = {}
    for blk in _extract_blocks(text, "symbol"):
        if "(lib_id " not in blk:
            continue
        m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        if not m_ref:
            continue
        m_unit = re.search(r"\(unit\s+(\d+)\)", blk)
        out.setdefault(m_ref.group(1), set()).add(int(m_unit.group(1)) if m_unit else 1)
    return out


def unplaced_unit_hint(
    index: Dict[str, Any],
    ref_libs: Dict[str, str],
    ref: str,
    pin: str,
    placed_units: Dict[str, set],
) -> Optional[str]:
    """A message naming the missing unit when ``ref.pin`` lives on an unplaced unit."""
    u = pin_unit(index, ref_libs, ref, pin)
    if u is None or u in placed_units.get(ref, set()):
        return None
    lib = ref_libs.get(ref, "?")
    return (
        f"pin {pin} of {ref} lives on unit {u} of {lib}, which is not placed on "
        f"the sheet; place that unit first (auto_power_units places a missing "
        f"power unit automatically)"
    )


def paper_bounds(text: str) -> Tuple[float, float]:
    """Sheet (width, height) in mm from ``(paper "<size>")``; A4 landscape default."""
    m = re.search(r'\(paper\s+"([^"]+)"', text)
    size = m.group(1) if m else "A4"
    portrait = bool(re.search(r"\(paper\s+\"[^\"]+\"\s+portrait\)", text))
    w, h = _PAPER_MM.get(size, _PAPER_MM["A4"])
    return (h, w) if portrait else (w, h)


def missing_power_units(text: str) -> List[Dict[str, Any]]:
    """Placed multi-unit symbols whose explicit power unit is not on the sheet.

    Returns ``[{"reference", "lib_id", "power_unit"}]``; empty when the symbol
    has no dedicated power unit in the library or that unit is already placed.
    """
    idx = parse_pin_index(text)
    ref_libs = ref_lib_ids(text)
    placed_units: Dict[str, set] = {}
    for blk in _extract_blocks(text, "symbol"):
        if "(lib_id " not in blk:
            continue
        m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        if not m_ref:
            continue
        m_unit = re.search(r"\(unit\s+(\d+)\)", blk)
        placed_units.setdefault(m_ref.group(1), set()).add(
            int(m_unit.group(1)) if m_unit else 1
        )
    out: List[Dict[str, Any]] = []
    for ref, lib in ref_libs.items():
        pu = idx.get("power_unit", {}).get(lib)
        if pu and pu not in placed_units.get(ref, set()):
            out.append({"reference": ref, "lib_id": lib, "power_unit": pu})
    return out


def audit_schematic(
    path: str,
    padding_mm: float = 0.05,
    grid: float = _GRID,
    check_bounds: bool = True,
    check_grid: bool = True,
) -> Dict[str, Any]:
    """Collision + grid + sheet-bounds audit of a saved .kicad_sch.

    Reuses ``detect_schematic_collisions`` for the AABB pass (symbols, pins,
    labels, wires) and adds a 50-mil anchor-grid check and a paper-bounds check.
    """
    p = Path(path)
    if not p.is_file():
        return {"success": False, "message": f"Schematic not found: {path}"}
    text = p.read_text(encoding="utf-8")

    col = detect_schematic_collisions({"schematicPath": str(p), "padding_mm": padding_mm})
    collisions = col.get("collisions", []) if col.get("success") else []

    off_grid: List[Dict[str, Any]] = []
    out_of_bounds: List[Dict[str, Any]] = []

    lib_map = _parse_lib_symbols(text) if (check_bounds or check_grid) else {}
    pw, ph = paper_bounds(text) if check_bounds else (None, None)

    for blk in _extract_blocks(text, "symbol"):
        if "(lib_id " not in blk:
            continue
        m_id = re.search(r'\(lib_id\s+"([^"]+)"\)', blk)
        m_at = re.search(r"\(at\s+([\d.\-]+)\s+([\d.\-]+)(?:\s+(\d+))?\)", blk)
        m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        if not (m_id and m_at):
            continue
        ref = m_ref.group(1) if m_ref else "?"
        cx, cy = float(m_at.group(1)), float(m_at.group(2))
        rot = int(m_at.group(3) or 0)
        m_unit = re.search(r"\(unit\s+(\d+)\)", blk)
        m_mirror = re.search(r"\(mirror\s+(x|y)\)", blk)
        unit = int(m_unit.group(1)) if m_unit else 1
        mirror = m_mirror.group(1) if m_mirror else None

        if check_grid:
            for axis, val in (("x", cx), ("y", cy)):
                if abs(val / grid - round(val / grid)) > 1e-3:
                    off_grid.append(
                        {
                            "reference": ref,
                            "axis": axis,
                            "value": val,
                            "nearest": round(round(val / grid) * grid, 4),
                        }
                    )

        if check_bounds and pw is not None:
            geom = lib_map.get((m_id.group(1), unit)) or lib_map.get((m_id.group(1), 1))
            if geom:
                x0, y0, x1, y1 = _transform_box(geom["bbox"], cx, cy, rot, mirror)
            else:
                x0, y0, x1, y1 = cx - 2.54, cy - 2.54, cx + 2.54, cy + 2.54
            if x0 < 0 or y0 < 0 or x1 > pw or y1 > ph:
                out_of_bounds.append(
                    {
                        "reference": ref,
                        "bbox": [round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3)],
                        "paper": [pw, ph],
                    }
                )

    missing_units = missing_power_units(text)

    return {
        "success": True,
        "sch_path": str(p),
        "collision_count": len(collisions),
        "collisions": collisions,
        "off_grid_count": len(off_grid),
        "off_grid": off_grid,
        "out_of_bounds_count": len(out_of_bounds),
        "out_of_bounds": out_of_bounds,
        "missing_power_units_count": len(missing_units),
        "missing_power_units": missing_units,
        "message": (
            f"{len(collisions)} collision(s), {len(off_grid)} off-grid, "
            f"{len(out_of_bounds)} out-of-bounds, "
            f"{len(missing_units)} missing power unit(s)"
        ),
    }
