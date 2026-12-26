"""
Batch schematic authoring commands.

Tools that place / edit / connect many things in one call to avoid per-item round-trips:
  - batch_add_components:            add many components at once
  - batch_edit_schematic_components: edit many components (value/footprint/reference/...)
  - replace_schematic_component:     swap a symbol, preserving position and field values
  - batch_add_no_connects:           add no-connect (X) flags to many pins
  - batch_connect:                   place net labels on many pins (with facing-label wiring)
  - batch_add_and_connect:           place components and wire their nets in one call
  - batch_replace_net_labels:        re-net pins, deleting every label already on them
  - batch_rename_net_label:          rename a net label everywhere on the sheet

The command class is constructed with a reference to the KiCADInterface so it can reuse
existing single-item handlers (add/edit/get_schematic_component) and the footprint library.
"""

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import sexpdata
from commands.collision_detect import _extract_blocks
from commands.dynamic_symbol_loader import DynamicSymbolLoader
from commands.pin_locator import PinLocator
from commands.schematic_audit import (
    audit_schematic,
    parse_pin_index,
    pin_type,
    placed_units_by_ref,
    ref_lib_ids,
    unplaced_unit_hint,
)
from commands.schematic_text_utils import (
    _extract_property_position,
    _find_facing_label,
    _find_placed_symbol_block,
    _find_project_root,
    _move_property_in_block,
    _straight_ahead,
)
from commands.wire_manager import (
    REPLACE_TOLERANCE_MM,
    WireManager,
    _SYM_AT,
    _SYM_GLOBAL_LABEL,
    _SYM_HIERARCHICAL_LABEL,
    _SYM_LABEL,
)
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.power_reference import resolve_placement_reference
from utils.sexpr_format import dumps as kicad_dumps
from utils.sexpr_format import escape_sexpr_string, match_paren
from utils.symbol_instances import add_missing_instances, instance_report

logger = logging.getLogger("kicad_interface")

_GRID = 1.27  # 50-mil KiCad schematic grid (mm)


def _snap(val: float) -> float:
    """Round a coordinate to the nearest 50-mil (1.27mm) schematic grid point."""
    return round(round(val / _GRID) * _GRID, 4)


_CONNECTIVITY_TOKENS = (
    "wire",
    "label",
    "global_label",
    "hierarchical_label",
    "junction",
    "no_connect",
    "bus",
    "bus_entry",
)


def _strip_connectivity(schematic_path: str) -> int:
    """Remove every top-level connectivity element from a .kicad_sch.

    Wires, (global/local/hierarchical) labels, junctions, no-connects and bus
    entries are deleted, leaving symbols and graphics untouched. This is the
    clean slate a label-driven sheet needs before it is re-wired: a previous
    run's stub wires end on global labels, and neither ``replace=True`` nor
    component deletion removes such a wire, so a re-placed pin would stay
    shorted to its old neighbour. Returns the number of elements removed.
    """
    from utils.paren_match import match_paren

    p = Path(schematic_path)
    text = p.read_text(encoding="utf-8")

    lib_start = text.find("(lib_symbols")
    lib_end = match_paren(text, lib_start) if lib_start >= 0 else -1

    removed = 0
    pieces: List[str] = []
    i = 0
    while True:
        j = text.find("(", i)
        if j < 0:
            pieces.append(text[i:])
            break
        # Never touch anything inside the embedded library definitions.
        if lib_start >= 0 and lib_start <= j <= lib_end:
            pieces.append(text[i : lib_end + 1])
            i = lib_end + 1
            continue
        name = re.match(r"[A-Za-z_][A-Za-z_0-9]*", text[j + 1 : j + 40])
        token = name.group(0) if name else ""
        if token in _CONNECTIVITY_TOKENS:
            end = match_paren(text, j)
            if end < 0:
                pieces.append(text[i:])
                break
            line_start = text.rfind("\n", 0, j) + 1
            if line_start >= i and text[line_start:j].strip() == "":
                pieces.append(text[i:line_start])  # drop the block's indentation
            else:
                pieces.append(text[i:j])
            removed += 1
            i = end + 1
            while i < len(text) and text[i] in " \t":
                i += 1
            if i < len(text) and text[i] == "\n":
                i += 1
            continue
        pieces.append(text[i : j + 1])
        i = j + 1

    if removed:
        p.write_bytes("".join(pieces).encode("utf-8"))
    return removed


def _field_positions_for_pins(cx, cy, all_pins):
    """Compute (Reference, Value) field positions from pin axis. Returns list of (name,x,y,angle)."""
    off = 2.54
    if len(all_pins) == 2:
        coords = list(all_pins.values())
        p1x = float(coords[0][0]) if isinstance(coords[0], (list, tuple)) else float(coords[0]["x"])
        p1y = float(coords[0][1]) if isinstance(coords[0], (list, tuple)) else float(coords[0]["y"])
        p2x = float(coords[1][0]) if isinstance(coords[1], (list, tuple)) else float(coords[1]["x"])
        p2y = float(coords[1][1]) if isinstance(coords[1], (list, tuple)) else float(coords[1]["y"])
        if abs(p1y - p2y) > abs(p1x - p2x):  # vertical pin axis -> labels left/right
            return [("Reference", round(cx - off, 4), cy, 0), ("Value", round(cx + off, 4), cy, 0)]
        return [("Reference", cx, round(cy - off, 4), 0), ("Value", cx, round(cy + off, 4), 0)]
    if all_pins:  # multi-pin -> above topmost / below bottommost
        pin_ys = [
            float(c[1]) if isinstance(c, (list, tuple)) else float(c["y"])
            for c in all_pins.values()
        ]
        return [
            ("Reference", cx, round(min(pin_ys) - off, 4), 0),
            ("Value", cx, round(max(pin_ys) + off, 4), 0),
        ]
    return [("Reference", cx, round(cy - off, 4), 0), ("Value", cx, round(cy + off, 4), 0)]


def _bbox_from_pins(all_pins, cx, cy):
    """body_bbox from pin spread (±1.27mm), or center ±2.54mm fallback."""
    try:
        if all_pins:
            xs = [c[0] if isinstance(c, (list, tuple)) else c["x"] for c in all_pins.values()]
            ys = [c[1] if isinstance(c, (list, tuple)) else c["y"] for c in all_pins.values()]
            return {
                "x_min": min(xs) - _GRID,
                "y_min": min(ys) - _GRID,
                "x_max": max(xs) + _GRID,
                "y_max": max(ys) + _GRID,
            }
    except Exception:
        pass
    return {"x_min": cx - 2.54, "y_min": cy - 2.54, "x_max": cx + 2.54, "y_max": cy + 2.54}


def _scan_placed_units(text: str) -> Tuple[Dict[str, set], Dict[str, Tuple[float, float]]]:
    """Return (placed_units_by_ref, first_position_by_ref) from a sheet's symbols.

    ``placed_units_by_ref`` maps each Reference to the set of unit numbers present
    (1 when the symbol carries no ``(unit n)``), and ``first_position_by_ref`` its
    first placement's (x, y) in file order.
    """
    placed_units: Dict[str, set] = {}
    placed_pos: Dict[str, Tuple[float, float]] = {}
    for blk in _extract_blocks(text, "symbol"):
        if "(lib_id " not in blk:
            continue
        m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        if not m_ref:
            continue
        m_unit = re.search(r"\(unit\s+(\d+)\)", blk)
        m_at = re.search(r"\(at\s+([\d.\-]+)\s+([\d.\-]+)", blk)
        ref = m_ref.group(1)
        placed_units.setdefault(ref, set()).add(int(m_unit.group(1)) if m_unit else 1)
        if m_at and ref not in placed_pos:
            placed_pos[ref] = (float(m_at.group(1)), float(m_at.group(2)))
    return placed_units, placed_pos


def _blocks_of_reference(text: str, reference: str):
    """Yield ``(start, end, block)`` for every placed symbol block of *reference*.

    A multi-unit part stores each unit as its own ``(symbol ...)`` block sharing
    one Reference, so editing "the component" means editing several blocks.
    Library-definition symbols (``(symbol "name" ...)``) are skipped.
    """
    lib_start = text.find("(lib_symbols")
    lib_end = match_paren(text, lib_start) if lib_start >= 0 else -1
    pattern = re.compile(r"\(symbol\s+\(")
    search = 0
    while True:
        m = pattern.search(text, search)
        if not m:
            return
        pos = m.start()
        if lib_start >= 0 and lib_start <= pos <= lib_end:
            search = lib_end + 1
            continue
        end = match_paren(text, pos)
        if end < 0:
            return
        block = text[pos : end + 1]
        if re.search(r'\(property\s+"Reference"\s+"' + re.escape(reference) + r'"', block):
            yield pos, end, block
        search = end + 1


def _rewrite_blocks(text: str, edits: List[Tuple[int, int, str]]) -> str:
    """Splice ``(start, end, new_block)`` edits into *text* (indices non-overlapping)."""
    out: List[str] = []
    last = 0
    for start, end, new_block in sorted(edits, key=lambda e: e[0]):
        out.append(text[last:start])
        out.append(new_block)
        last = end + 1
    out.append(text[last:])
    return "".join(out)


class SchematicBatchCommands:
    """Handlers for batch schematic authoring. Holds a back-reference to KiCADInterface."""

    def __init__(self, iface):
        self.iface = iface

    def _post_batch_audit(self, sch_path, enabled: bool = True) -> Dict[str, Any]:
        """Geometry audit of the saved sheet: collisions, grid, bounds, power units.

        A bounding-box scan cannot replace ERC, but it catches the overlaps,
        off-grid anchors and out-of-frame placements a batch can introduce
        silently. Disable per call with ``audit=false``.
        """
        if not enabled:
            return {}
        try:
            a = audit_schematic(str(sch_path))
        except Exception as exc:  # never let the audit break a successful write
            return {"audit_error": str(exc)}
        if not a.get("success"):
            return {"audit_error": a.get("message")}
        return {
            "collisions": a.get("collisions", []),
            "collision_count": a.get("collision_count", 0),
            "off_grid": a.get("off_grid", []),
            "out_of_bounds": a.get("out_of_bounds", []),
            "out_of_bounds_count": a.get("out_of_bounds_count", 0),
            "missing_power_units": a.get("missing_power_units", []),
        }

    def batch_add_components(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Add multiple components to a schematic in a single call."""
        logger.info("Batch adding components to schematic")
        try:
            schematic_path = params.get("schematicPath")
            components = params.get("components", [])
            origin_x = params.get("origin_x", 0) or 0
            origin_y = params.get("origin_y", 0) or 0
            auto_position_fields = params.get("auto_position_fields", True)

            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}
            if not components:
                return {
                    "success": False,
                    "message": "components list is required and must be non-empty",
                }

            schematic_file = Path(schematic_path)
            project_path = schematic_file.parent
            loader = DynamicSymbolLoader(project_path=project_path)
            locator = PinLocator()

            results: List[Dict[str, Any]] = []
            errors: List[Dict[str, Any]] = []

            for index, comp in enumerate(components):
                symbol = comp.get("symbol", "")
                if ":" not in symbol:
                    errors.append(
                        {
                            "index": index,
                            "symbol": symbol,
                            "reference": comp.get("reference", "?"),
                            "error": "symbol must be 'Library:SymbolName'",
                        }
                    )
                    continue

                library, sym_name = symbol.split(":", 1)
                # Same rule as add_schematic_component (#524): a power symbol
                # without a reference, or with "#PWR?", gets the next free
                # #PWRnn (PWR_FLAG: #FLGnn). Each placement is written before
                # the next is resolved, so a batch of them gets distinct
                # numbers. Any other symbol needs a reference; it used to be
                # placed silently as "X?".
                reference, reference_error = resolve_placement_reference(
                    loader, schematic_file, library, sym_name, comp.get("reference")
                )
                if reference_error is not None:
                    errors.append(
                        {
                            "index": index,
                            "symbol": symbol,
                            "reference": comp.get("reference") or "?",
                            "error": reference_error,
                        }
                    )
                    continue
                assert reference is not None
                value = comp.get("value", sym_name)
                footprint = comp.get("footprint", "")
                pos = comp.get("position", {})
                x = (pos.get("x", 0) if isinstance(pos, dict) else 0) + origin_x
                y = (pos.get("y", 0) if isinstance(pos, dict) else 0) + origin_y
                rotation = comp.get("rotation", 0)
                include_pins = comp.get("includePins", False)
                # Multi-unit parts place one unit per entry, all sharing the
                # reference. Without this the batch could only ever place unit 1,
                # so an FPGA split into five units had to go in one call per unit
                # — exactly the round-trips the batch exists to avoid.
                unit = int(comp.get("unit", 1) or 1)
                # Whether the caller named a unit. A part placed without one gets
                # its dedicated power unit auto-placed below (74HC04 unit 7).
                unit_explicit = comp.get("unit") is not None
                # "Exclude from board" (on_board): an explicit flag wins; a
                # power/flag symbol is excluded automatically. Mirrors
                # add_schematic_component so the two paths agree.
                exclude_from_board = comp.get("excludeFromBoard")
                if exclude_from_board is not None:
                    exclude_from_board = bool(exclude_from_board)

                try:
                    loader.add_component(
                        schematic_file,
                        library,
                        sym_name,
                        reference=reference,
                        value=value,
                        footprint=footprint,
                        x=x,
                        y=y,
                        unit=unit,
                        angle=rotation,
                        project_path=project_path,
                        exclude_from_board=exclude_from_board,
                    )

                    entry: Dict[str, Any] = {
                        "index": index,
                        "reference": reference,
                        "symbol": symbol,
                        "unit": unit,
                        "unit_explicit": unit_explicit,
                        "snapped_position": {"x": _snap(x), "y": _snap(y)},
                    }
                    entry.update(instance_report(loader.placed_instances))

                    if footprint and self.iface.footprint_library.find_footprint(footprint) is None:
                        entry["footprint_warning"] = (
                            f"Footprint '{footprint}' was not found in any registered footprint library "
                            "(validation only — the string WAS written to the Footprint field). "
                            "Use search_footprints to find a valid footprint string."
                        )

                    locator._schematic_cache.pop(str(schematic_file), None)
                    all_pins = locator.get_all_symbol_pins(schematic_file, reference) or {}

                    block_text = None
                    raw_content = schematic_file.read_text(encoding="utf-8")
                    block_text, block_start, block_end = _find_placed_symbol_block(
                        raw_content, reference, unit
                    )
                    if auto_position_fields and block_text:
                        cx, cy = _snap(x), _snap(y)
                        new_block = block_text
                        for prop, px, py, pa in _field_positions_for_pins(cx, cy, all_pins):
                            new_block, _ = _move_property_in_block(
                                new_block, prop, px, py, pa, True
                            )
                        if new_block != block_text:
                            raw_content = (
                                raw_content[:block_start] + new_block + raw_content[block_end + 1 :]
                            )
                            schematic_file.write_bytes(raw_content.encode("utf-8"))
                            block_text = new_block

                    if block_text:
                        ref_pos = _extract_property_position(block_text, "Reference")
                        val_pos = _extract_property_position(block_text, "Value")
                        if ref_pos:
                            entry["ref_position"] = ref_pos
                        if val_pos:
                            entry["value_position"] = val_pos

                    if include_pins:
                        pins_def = locator.get_symbol_pins(schematic_file, symbol) or {}
                        pins = {
                            pin_num: {
                                "x": coords[0],
                                "y": coords[1],
                                "name": pins_def.get(str(pin_num), {}).get("name", str(pin_num)),
                            }
                            for pin_num, coords in all_pins.items()
                        }
                        entry["pins"] = pins
                        if not pins:
                            entry["pins_error"] = (
                                f"Pin extraction returned no data for {reference} ({symbol}). "
                                "Use get_schematic_pin_locations as a follow-up if needed."
                            )

                    entry["body_bbox"] = _bbox_from_pins(all_pins, _snap(x), _snap(y))
                    results.append(entry)

                except Exception as e:
                    logger.error(f"Error adding {reference} ({symbol}): {e}")
                    errors.append(
                        {"index": index, "symbol": symbol, "reference": reference, "error": str(e)}
                    )

            # Placement already writes an instance entry for every use of this
            # sheet (#428). This fills in any symbol already on the sheet that
            # lacks one, and only for this sheet: running the fixer over every
            # parent that names it rewalked each parent's whole subtree.
            # Best-effort.
            try:
                add_missing_instances([schematic_file])
            except Exception as e:
                logger.warning(f"Instance entries for {schematic_file} not checked: {e}")

            placement_bbox = None
            bbs = [r["body_bbox"] for r in results if "body_bbox" in r]
            if bbs:
                placement_bbox = {
                    "x_min": min(b["x_min"] for b in bbs),
                    "y_min": min(b["y_min"] for b in bbs),
                    "x_max": max(b["x_max"] for b in bbs),
                    "y_max": max(b["y_max"] for b in bbs),
                }

            result = {
                "success": len(errors) == 0,
                "added": results,
                "errors": errors,
                "added_count": len(results),
                "error_count": len(errors),
                "placement_bbox": placement_bbox,
            }

            # A multi-unit symbol placed without an explicit unit (the caller
            # just said "U4") leaves its dedicated power unit (74HC04 unit 7)
            # off the sheet, so VCC/GND have no pin to attach to. Place it
            # beside the part's first unit unless the caller opted out with
            # auto_power_unit=false.
            if params.get("auto_power_unit", True):
                refs_no_unit = [
                    r["reference"] for r in results if not r.get("unit_explicit")
                ]
                if refs_no_unit:
                    auto_units = self._auto_instantiate_power_units(
                        schematic_file, refs_no_unit
                    )
                    if auto_units:
                        result["auto_placed_units"] = auto_units

            result.update(self._post_batch_audit(schematic_file, params.get("audit", True)))
            return result

        except Exception as e:
            logger.error(f"Error in batch_add_components: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    def batch_edit_schematic_components(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Edit multiple components in one call.

        Each reference goes through the single-component handler, but the
        standard fields (value / footprint / reference rename) are applied to
        *every* placed unit of the part first, so a multi-unit symbol is not
        left half-renamed (the single handler stops at the first unit).
        """
        logger.info("Batch editing schematic components")
        schematic_path = params.get("schematicPath")
        components = params.get("components")

        if not schematic_path:
            return {"success": False, "message": "schematicPath is required"}
        if not components or not isinstance(components, dict):
            return {
                "success": False,
                "message": "components must be a dict {reference: {footprint?, value?, newReference?}}",
            }

        updated: Dict[str, Any] = {}
        errors: List[Dict[str, Any]] = []
        for reference, props in components.items():
            result = self._edit_component_multi_unit(schematic_path, reference, props)
            if result.get("success"):
                updated[reference] = result.get("updated", {})
            else:
                errors.append(
                    {"reference": reference, "error": result.get("message", "Unknown error")}
                )

        result: Dict[str, Any] = {
            "success": len(errors) == 0,
            "updated_count": len(updated),
            "error_count": len(errors),
            "updated": updated,
            "errors": errors,
        }
        result.update(self._post_batch_audit(schematic_path, params.get("audit", True)))
        return result

    def _edit_component_multi_unit(
        self, schematic_path, reference, props: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Edit one component; value/footprint/newReference reach every unit.

        KiCAD stores each unit of a multi-unit part as its own ``(symbol ...)``
        block sharing one Reference; the single-item editor stops at the first
        block, so renaming or revaluing a 74HC04 touched only unit 1 and left
        units 2-6 (and the power unit) stale. Here the standard fields are
        rewritten on every block directly, then the residual edits (custom
        properties, field positions) go to the single editor.
        """
        sch_file = Path(schematic_path)
        try:
            text = sch_file.read_text(encoding="utf-8")
        except Exception:
            # Unreadable file (or a mocked interface): the single editor owns
            # the outcome and its error message.
            return self.iface._handle_edit_schematic_component(
                {"schematicPath": str(schematic_path), "reference": reference, **props}
            )
        placed_units, _ = _scan_placed_units(text)
        units = placed_units.get(reference, set())
        if len(units) <= 1:
            return self.iface._handle_edit_schematic_component(
                {"schematicPath": str(schematic_path), "reference": reference, **props}
            )

        changed = self._apply_fields_all_units(
            sch_file,
            reference,
            props.get("newReference"),
            props.get("value"),
            props.get("footprint"),
            props.get("excludeFromBoard"),
        )
        residual = {
            k: v
            for k, v in props.items()
            if k in ("fieldPositions", "properties", "removeProperties")
        }
        result: Dict[str, Any] = {
            "success": True,
            "updated": {"units": sorted(units), "units_changed": changed},
        }
        if residual:
            target_ref = props.get("newReference") or reference
            r2 = self.iface._handle_edit_schematic_component(
                {"schematicPath": str(schematic_path), "reference": target_ref, **residual}
            )
            if not r2.get("success"):
                return r2
            result["updated"].update(r2.get("updated", {}))
        return result

    def _apply_fields_all_units(
        self, sch_file, old_ref, new_ref, new_value, new_footprint, new_on_board=None
    ) -> int:
        """Rewrite value / footprint / reference / on_board on every placed block.

        Returns the number of blocks changed; a no-op (0) when none of the
        fields is supplied. ``new_on_board`` carries the ``excludeFromBoard``
        flag so a multi-unit part is not left half-excluded.
        """
        if (
            new_ref is None
            and new_value is None
            and new_footprint is None
            and new_on_board is None
        ):
            return 0
        text = sch_file.read_text(encoding="utf-8")
        edits: List[Tuple[int, int, str]] = []
        for start, end, block in _blocks_of_reference(text, old_ref):
            new_block = block
            if new_footprint is not None:
                new_block = re.sub(
                    r'(\(property\s+"Footprint"\s+)"[^"]*"',
                    lambda m: m.group(1) + '"' + escape_sexpr_string(str(new_footprint)) + '"',
                    new_block,
                )
            if new_value is not None:
                new_block = re.sub(
                    r'(\(property\s+"Value"\s+)"[^"]*"',
                    lambda m: m.group(1) + '"' + escape_sexpr_string(str(new_value)) + '"',
                    new_block,
                )
            if new_ref is not None:
                new_block = re.sub(
                    r'(\(property\s+"Reference"\s+)"[^"]*"',
                    lambda m: m.group(1) + '"' + escape_sexpr_string(str(new_ref)) + '"',
                    new_block,
                )
                # The (reference "...") leaves inside (instances) are what
                # netlist export / PCB sync read, so rename those too.
                new_block = re.sub(
                    r'(\(reference\s+)"' + re.escape(old_ref) + r'"',
                    lambda m: m.group(1) + '"' + escape_sexpr_string(str(new_ref)) + '"',
                    new_block,
                )
            if new_on_board is not None:
                new_block = self.iface._set_symbol_flag_in_block(
                    new_block, "on_board", "no" if new_on_board else "yes"
                )
            if new_block != block:
                edits.append((start, end, new_block))
        if edits:
            sch_file.write_bytes(_rewrite_blocks(text, edits).encode("utf-8"))
        return len(edits)

    def replace_schematic_component(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Replace a placed symbol with a different symbol, preserving position and fields."""
        logger.info("Replacing schematic component")
        try:
            schematic_path = params.get("schematicPath")
            reference = params.get("reference")
            new_symbol = params.get("newSymbol")
            new_rotation = params.get("newRotation")

            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}
            if not reference:
                return {"success": False, "message": "reference is required"}
            if not new_symbol:
                return {
                    "success": False,
                    "message": "newSymbol is required (e.g. 'Device:D_Zener')",
                }
            if ":" not in new_symbol:
                return {"success": False, "message": "newSymbol must be in 'Library:Symbol' format"}
            new_library, new_type = new_symbol.split(":", 1)

            sch_file = Path(schematic_path)
            if not sch_file.exists():
                return {"success": False, "message": f"Schematic not found: {schematic_path}"}

            comp_info = self.iface._handle_get_schematic_component(
                {"schematicPath": schematic_path, "reference": reference}
            )
            if not comp_info.get("success"):
                return {
                    "success": False,
                    "message": f"Cannot find component '{reference}': {comp_info.get('message', '')}",
                }

            old_pos = comp_info.get("position", {})
            old_x = old_pos.get("x", 0)
            old_y = old_pos.get("y", 0)
            old_rotation = old_pos.get("angle", 0)
            old_fields = comp_info.get("fields", {})
            use_rotation = new_rotation if new_rotation is not None else old_rotation

            content = sch_file.read_text(encoding="utf-8")
            blocks = list(_blocks_of_reference(content, reference))
            if not blocks:
                return {
                    "success": False,
                    "message": f"Component '{reference}' not found in schematic file",
                }

            # A multi-unit part is several (symbol ...) blocks sharing one
            # Reference. Capture each unit's placement, remove *all* of them,
            # then re-add the new symbol once per unit so no orphan unit (a
            # stale unit 7 carrying the old lib_id) is left behind.
            unit_specs: List[Dict[str, Any]] = []
            for _start, _end, block in blocks:
                m_unit = re.search(r"\(unit\s+(\d+)\)", block)
                m_at = re.search(r"\(at\s+([\d.\-]+)\s+([\d.\-]+)(?:\s+(\d+))?", block)
                ux, uy, uang = old_x, old_y, use_rotation
                if m_at:
                    ux, uy = float(m_at.group(1)), float(m_at.group(2))
                    if m_at.group(3) is not None:
                        uang = int(m_at.group(3))
                unit_specs.append(
                    {
                        "unit": int(m_unit.group(1)) if m_unit else 1,
                        "x": ux,
                        "y": uy,
                        "angle": uang,
                    }
                )
            new_content = _rewrite_blocks(content, [(s, e, "") for s, e, _b in blocks])
            sch_file.write_bytes(new_content.encode("utf-8"))

            derived_project_path = _find_project_root(sch_file.parent)
            loader = DynamicSymbolLoader(project_path=derived_project_path)

            def _field_value(name, default):
                fd = old_fields.get(name)
                return (
                    fd.get("value", default)
                    if isinstance(fd, dict)
                    else (fd if fd is not None else default)
                )

            old_value = _field_value("Value", new_type)
            old_footprint = _field_value("Footprint", "")

            for spec in unit_specs:
                loader.add_component(
                    sch_file,
                    new_library,
                    new_type,
                    reference=reference,
                    value=old_value,
                    footprint=old_footprint,
                    x=spec["x"],
                    y=spec["y"],
                    unit=spec["unit"],
                    angle=spec["angle"],
                    project_path=derived_project_path,
                )

            fields_to_restore = {}
            for fname, fdata in old_fields.items():
                if fname in ("Reference", "Value", "Footprint"):
                    continue
                fields_to_restore[fname] = (
                    fdata.get("value", "") if isinstance(fdata, dict) else str(fdata)
                )

            if fields_to_restore:
                # Restore the remaining fields through the block-scoped component
                # editor. A plain regex substitution over the whole file (the
                # previous implementation) replaced the FIRST matching
                # (property "<name>" ...) in the file, which for common field
                # names like "Description" lives inside lib_symbols — corrupting
                # an unrelated library symbol definition instead of this
                # component instance.
                restore_result = self.iface._handle_edit_schematic_component(
                    {
                        "schematicPath": schematic_path,
                        "reference": reference,
                        "properties": {
                            fname: {"value": fval} for fname, fval in fields_to_restore.items()
                        },
                    }
                )
                if not restore_result.get("success"):
                    logger.warning(
                        "Could not restore fields %s on %s after replace: %s",
                        sorted(fields_to_restore),
                        reference,
                        restore_result.get("message"),
                    )

            pin_locator = PinLocator()
            pins_raw = pin_locator.get_all_symbol_pins(sch_file, reference) or {}
            pins_def = pin_locator.get_symbol_pins(sch_file, f"{new_library}:{new_type}") or {}
            pins = {
                pin_num: {
                    "x": coords[0],
                    "y": coords[1],
                    "name": pins_def.get(str(pin_num), {}).get("name", str(pin_num)),
                }
                for pin_num, coords in pins_raw.items()
            }

            result: Dict[str, Any] = {
                "success": True,
                "reference": reference,
                "newSymbol": new_symbol,
                "units": [s["unit"] for s in unit_specs],
                "position": {"x": old_x, "y": old_y, "rotation": use_rotation},
                "pins": pins,
                "message": (
                    f"Replaced {reference} with {new_symbol} at ({old_x}, {old_y})"
                    f" ({len(unit_specs)} unit(s))"
                ),
            }
            result.update(self._post_batch_audit(schematic_path, params.get("audit", True)))
            return result

        except Exception as e:
            logger.error(f"Error replacing schematic component: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    def batch_add_no_connects(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Add no-connect flags to multiple pins in a single call."""
        logger.info("Batch adding no-connect flags")
        try:
            schematic_path = params.get("schematicPath")
            pins = params.get("pins", [])
            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}
            if not pins:
                return {"success": False, "message": "pins list is required and must be non-empty"}

            sch_path = Path(schematic_path)
            locator = PinLocator()
            placed: List[Dict[str, Any]] = []
            failed: List[Dict[str, Any]] = []
            rejected: List[Dict[str, Any]] = []
            force = bool(params.get("force", False))
            # Pin-type guard: an unused CMOS *input* left floating oscillates and
            # draws excess supply current, so it must be tied to a rail (in
            # batch_connect), never marked no-connect. Only outputs / genuinely
            # unused pins may carry an X flag. Types come from the schematic's
            # embedded lib_symbols, so the check follows the symbol actually
            # placed. Pass force=true to override.
            try:
                _txt = sch_path.read_text(encoding="utf-8")
                _pin_idx = parse_pin_index(_txt)
                _ref_libs = ref_lib_ids(_txt)
                _placed_units = placed_units_by_ref(_txt)
            except Exception:
                _pin_idx, _ref_libs, _placed_units = {"pins": {}}, {}, {}

            for entry in pins:
                comp_ref = entry.get("componentRef")
                pin_name = entry.get("pinName")
                if not comp_ref or pin_name is None:
                    failed.append(
                        {"entry": entry, "reason": "componentRef and pinName are required"}
                    )
                    continue
                _ptype = pin_type(_pin_idx, _ref_libs, comp_ref, str(pin_name))
                if not force and _ptype in ("input", "power_in"):
                    rejected.append(
                        {
                            "componentRef": comp_ref,
                            "pinName": str(pin_name),
                            "pinType": _ptype,
                            "reason": (
                                f"{_ptype} pin must not be no-connected; tie it to a "
                                "power rail (or a defined level) in batch_connect, or "
                                "pass force=true to override"
                            ),
                        }
                    )
                    continue
                try:
                    pin_loc = locator.get_pin_location(sch_path, comp_ref, str(pin_name))
                    if not pin_loc:
                        all_pins = locator.get_all_symbol_pins(sch_path, comp_ref) or {}
                        if len(all_pins) == 1:
                            pin_loc = next(iter(all_pins.values()))
                        else:
                            avail = sorted(all_pins.keys()) if all_pins else []
                            # A pin that exists in the embedded symbol but on a
                            # unit not placed on the sheet (74HC04 unit 7) reads
                            # as "pin not found"; name the missing unit instead.
                            hint = unplaced_unit_hint(
                                _pin_idx, _ref_libs, comp_ref, str(pin_name), _placed_units
                            )
                            failed.append(
                                {
                                    "componentRef": comp_ref,
                                    "pinName": str(pin_name),
                                    "reason": hint or f"Pin not found; available: {avail}",
                                }
                            )
                            continue
                    if WireManager.add_no_connect(sch_path, pin_loc):
                        placed.append(
                            {
                                "componentRef": comp_ref,
                                "pinName": str(pin_name),
                                "position": {"x": pin_loc[0], "y": pin_loc[1]},
                            }
                        )
                    else:
                        failed.append(
                            {
                                "componentRef": comp_ref,
                                "pinName": str(pin_name),
                                "reason": "add_no_connect returned False",
                            }
                        )
                except Exception as pin_err:
                    failed.append(
                        {"componentRef": comp_ref, "pinName": str(pin_name), "reason": str(pin_err)}
                    )

            result: Dict[str, Any] = {
                "success": len(failed) == 0,
                "message": (
                    f"Placed {len(placed)} no-connect marker(s), {len(failed)} failed, "
                    f"{len(rejected)} rejected (input/power_in)"
                ),
                "placed": placed,
                "failed": failed,
            }
            if rejected:
                result["rejected"] = rejected
                result["warnings"] = [
                    f"{r['componentRef']}.{r['pinName']} ({r['pinType']}) was not "
                    "no-connected: tie unused inputs to a power rail instead."
                    for r in rejected
                ]
            return result
        except Exception as e:
            logger.error(f"Error in batch_add_no_connects: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    def batch_connect(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Place net labels on multiple pins in a single call, with facing-label wiring.

        labelType (default "label") selects the label kind:
          - "label":        sheet-local net label (connects only within this sheet)
          - "global_label": connects across all sheets in the design by name
        Facing-label auto-wiring only applies to local labels; global labels join
        their net by name, so one is placed per pin with no inter-label wiring.
        """
        logger.info("Batch connect: placing net labels on multiple pins")
        try:
            schematic_path = params.get("schematicPath")
            connections = params.get("connections")
            replace = bool(params.get("replace", False))
            # A label straight on the pin end sits over the pin number and name;
            # stubLength draws a short wire out of the pin first and puts the
            # label at its end, the way schematics are normally drawn.
            stub = float(params.get("stubLength") or 0.0)
            label_type = params.get("labelType") or params.get("label_type") or "label"
            if label_type not in ("label", "global_label"):
                return {
                    "success": False,
                    "message": (
                        f"invalid labelType '{label_type}'; expected 'label' or 'global_label'"
                    ),
                }

            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}
            if not connections or not isinstance(connections, dict):
                return {
                    "success": False,
                    "message": "connections must be a dict {ref: {pin: netName}}",
                }

            sch_path = Path(schematic_path)

            # Explicit power-unit handling: a multi-unit symbol whose power unit
            # (the unit whose pins are all power_in -- e.g. 74HC04 unit 7, which
            # carries GND/VCC) is not placed cannot have those pins connected.
            # Place it next to the part's first placed unit before resolving pins.
            auto_power_units = bool(params.get("auto_power_units", True))
            auto_placed_units: List[Dict[str, Any]] = []
            if auto_power_units:
                auto_placed_units = self._auto_place_power_units(sch_path, connections)

            locator = PinLocator()

            try:
                from commands.schematic import SchematicLoadError, SchematicManager

                SchematicManager.load_schematic(str(sch_path))
            except SchematicLoadError as parse_err:
                response = parse_err.to_response()
                response["message"] += " All pin operations aborted."
                return response

            # Resolve pins from the sheet's embedded lib_symbols so a pin that
            # lives on a unit not placed here is reported as such (with the
            # unit number), not as a bare "pin not found".
            try:
                _txt = sch_path.read_text(encoding="utf-8")
                _pin_idx = parse_pin_index(_txt)
                _ref_libs = ref_lib_ids(_txt)
                _placed_units = placed_units_by_ref(_txt)
            except Exception:
                _pin_idx, _ref_libs, _placed_units = {"pins": {}}, {}, {}

            placed: List[Dict[str, Any]] = []
            failed: List[Dict[str, Any]] = []
            placed_positions: Dict[tuple, str] = {}
            # Planned edits, applied in one read-modify-write after the loop.
            # Resolving every pin first, while the file is unchanged, keeps the
            # PinLocator cache valid; writing per pin reparsed the whole sheet
            # two or three times per label (about 2.4 s per label on an
            # 11,000-line sheet), so a dozen labels ran past the bridge timeout.
            new_labels: List[tuple] = []  # (net, position, label_type, orientation)
            new_wires: List[tuple] = []  # (start, end)
            to_clear: List[tuple] = []  # (net, position) for replace=True

            def _facing_planned(net_name, position, orientation, proximity_mm=14.0):
                """A label planned earlier in this batch that faces *position*.

                Mirrors _find_facing_label for labels not yet in the file, so a
                pair of facing pins in one batch is still joined by a wire. The
                same _straight_ahead gate applies: a label off the pin's axis
                would get a diagonal wire.
                """
                facing = (int(round(orientation)) % 360 + 180) % 360
                px, py = float(position[0]), float(position[1])
                for net, pos, kind, angle in new_labels:
                    if kind != "label" or net != net_name or angle % 360 != facing:
                        continue
                    if ((pos[0] - px) ** 2 + (pos[1] - py) ** 2) ** 0.5 > proximity_mm:
                        continue
                    if _straight_ahead(position, orientation, pos):
                        return [pos[0], pos[1]]
                return None

            # With replace=True the old labels at this batch's pins (and stub ends)
            # are removed in the same write. _find_facing_label still reads the
            # unchanged file, so it could pick such a label as the wiring target
            # for another pin, and the write then renames it: re-netting R1.2 from
            # X to Y while R2.1 asks for X wired R2.1 onto Y. Collect every
            # position this batch clears first, and skip facing labels there.
            cleared_by_batch: List[Tuple[float, float]] = []
            # replace=True also removes an earlier run's stub: the wire from the
            # pin to a local label, and that label, whatever stub length the
            # earlier run used. Clearing only this call's pin and stub end left
            # the old wire and label, and the pin on both nets.
            remove_wires: List[tuple] = []
            kept_wires: List[tuple] = []  # (ref, pin, net, far end) of wires left alone
            if replace:
                batch_pins: List[tuple] = []  # (ref, pin, net, [x, y])
                for c_ref, c_pins in connections.items():
                    if not isinstance(c_pins, dict):
                        continue
                    for c_pin, c_net in c_pins.items():
                        try:
                            c_pos = locator.get_pin_location(sch_path, c_ref, str(c_pin))
                            if not c_pos:
                                c_all = locator.get_all_symbol_pins(sch_path, c_ref) or {}
                                if len(c_all) != 1:
                                    continue
                                c_pin = next(iter(c_all))
                                c_pos = c_all[c_pin]
                            cx, cy = float(c_pos[0]), float(c_pos[1])
                            cleared_by_batch.append((cx, cy))
                            batch_pins.append((c_ref, str(c_pin), c_net, [cx, cy]))
                            if stub > 0:
                                c_angle = locator.get_pin_angle(sch_path, c_ref, str(c_pin)) or 0
                                c_orient = int(round(c_angle / 90) * 90) % 360
                                dx, dy = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}[
                                    c_orient
                                ]
                                cleared_by_batch.append((cx + dx * stub, cy + dy * stub))
                        except Exception:
                            continue
                if batch_pins:
                    with open(sch_path, "r", encoding="utf-8") as sf:
                        sch_now = sexpdata.loads(sf.read())
                    for w in WireManager.pin_label_wires(sch_now, [p[3] for p in batch_pins]):
                        owner = next(p for p in batch_pins if p[3] == w["pin"])
                        if w["far_is_pin"] or not w["local"]:
                            # A "wired to existing label" wire ends on another
                            # pin, whose label stays; a global or hierarchical
                            # label is not ours to remove. Checked after the loop.
                            kept_wires.append((owner[0], owner[1], owner[2], w["far"]))
                            continue
                        remove_wires.append((w["pin"], w["far"]))
                        if not w["far_shared"]:
                            # Only this pin's stub uses the label: it goes too.
                            # When another wire also ends there, the label
                            # still names that wire's net and stays.
                            to_clear.append((owner[2], w["far"]))
                            cleared_by_batch.append((w["far"][0], w["far"][1]))

            def _cleared_here(pos) -> bool:
                # Same per-axis test and tolerance as the clear in
                # add_labels_and_wires, so the two always agree.
                px, py = float(pos[0]), float(pos[1])
                return any(
                    abs(px - cx) < REPLACE_TOLERANCE_MM and abs(py - cy) < REPLACE_TOLERANCE_MM
                    for cx, cy in cleared_by_batch
                )

            for ref, pin_map in connections.items():
                if not isinstance(pin_map, dict):
                    failed.append({"ref": ref, "reason": "pin_map must be a dict {pin: netName}"})
                    continue
                for pin_id, net_name in pin_map.items():
                    try:
                        resolved_pin = str(pin_id)
                        position = locator.get_pin_location(sch_path, ref, resolved_pin)
                        if not position:
                            all_pins = locator.get_all_symbol_pins(sch_path, ref) or {}
                            if len(all_pins) == 1:
                                resolved_pin = next(iter(all_pins))
                                position = all_pins[resolved_pin]
                            else:
                                avail = sorted(all_pins.keys()) if all_pins else []
                                hint = unplaced_unit_hint(
                                    _pin_idx, _ref_libs, ref, resolved_pin, _placed_units
                                )
                                failed.append(
                                    {
                                        "ref": ref,
                                        "pin": resolved_pin,
                                        "reason": hint or f"pin not found; available: {avail}",
                                    }
                                )
                                continue

                        pos_key = (round(float(position[0]), 2), round(float(position[1]), 2))
                        entry = {
                            "ref": ref,
                            "pin": str(pin_id),
                            "net": net_name,
                            "position": {"x": position[0], "y": position[1]},
                        }
                        if placed_positions.get(pos_key) == net_name:
                            entry["note"] = (
                                "deduped: label already placed at this coordinate for this net"
                            )
                            placed.append(entry)
                            continue

                        # Orient the label along the pin's OUTWARD direction, the
                        # way eeschema does: the label is anchored at the pin
                        # endpoint and its text runs away from the body. KiCad
                        # pairs angle 0/90 with `justify left` (text grows right/
                        # up) and 180/270 with `justify right` (text grows left/
                        # down) — WireManager.add_label follows the same pairing.
                        # Turning the label back on itself (the old 0->180 map)
                        # laid every right-hand pin's net name across the symbol
                        # body, and since `justify` is not separately settable it
                        # could not be corrected without hand-editing the file.
                        raw_angle = locator.get_pin_angle(sch_path, ref, resolved_pin) or 0
                        orientation = int(round(raw_angle / 90) * 90) % 360

                        dx, dy = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}[orientation]
                        stub_end = [
                            round(float(position[0]) + dx * stub, 4),
                            round(float(position[1]) + dy * stub, 4),
                        ]
                        if replace:
                            # Every pin of the batch, whichever branch it takes
                            # below: a pin wired to another pin's label used to
                            # keep its own old label, joining the two nets. This
                            # is also what cleared_by_batch assumed.
                            to_clear.append((net_name, list(position)))
                            if stub > 0:
                                # An earlier stub run left this net's label at
                                # the stub end; without this a re-run stacks a
                                # second label there.
                                to_clear.append((net_name, list(stub_end)))

                        # Facing-label auto-wiring is only meaningful for local labels;
                        # global labels join their net by name (one placed per pin).
                        existing_pos = None
                        if label_type == "label":
                            existing_pos = _find_facing_label(
                                sch_path, net_name, position, orientation
                            )
                            if existing_pos and _cleared_here(existing_pos):
                                existing_pos = None  # replaced by this batch: not a target
                            existing_pos = existing_pos or _facing_planned(
                                net_name, position, orientation
                            )
                        if existing_pos:
                            new_wires.append((list(position), existing_pos))
                            entry["note"] = (
                                f"wired to existing label at ({existing_pos[0]},{existing_pos[1]})"
                            )
                        else:
                            label_at = position
                            if stub > 0:
                                label_at = stub_end
                                new_wires.append((list(position), label_at))
                                entry["label_position"] = {"x": label_at[0], "y": label_at[1]}
                            new_labels.append((net_name, label_at, label_type, orientation))
                        placed.append(entry)
                        placed_positions[pos_key] = net_name
                    except Exception as pin_err:
                        failed.append({"ref": ref, "pin": str(pin_id), "reason": str(pin_err)})

            # Old labels (replace=True) are removed in the same write that adds
            # the new ones: a failed write then leaves the sheet as it was,
            # instead of with the old labels gone and nothing in their place.
            if not WireManager.add_labels_and_wires(
                sch_path,
                new_labels,
                new_wires,
                clear=to_clear,
                tolerance=REPLACE_TOLERANCE_MM,
                remove_wires=remove_wires,
            ):
                failed.extend(dict(e, reason="writing the schematic failed") for e in placed)
                placed = []

            result: Dict[str, Any] = {
                "success": len(failed) == 0,
                "message": f"Placed {len(placed)} label(s), {len(failed)} failed",
                "placed": placed,
                "failed": failed,
            }
            if auto_placed_units:
                result["auto_placed_units"] = auto_placed_units

            # Short & direction guard: never tie two output / power_out pins
            # onto one net (two drivers fighting each other).
            net_errors = self._net_direction_errors(sch_path, connections)
            if net_errors:
                result["net_errors"] = net_errors
                result["success"] = False

            # Optional: attach a PWR_FLAG to power nets that have power_in pins
            # but no power_out driver, so ERC stops reporting them undriven.
            if bool(params.get("auto_power_flags", False)):
                flags = self._auto_place_power_flags(sch_path, connections, locator)
                if flags:
                    result["power_flags"] = flags

            # Optional single-call validation via kicad-cli ERC.
            if bool(params.get("run_erc", False)):
                try:
                    from commands.collision_detect import run_schematic_erc

                    erc = run_schematic_erc({"schematicPath": str(sch_path)})
                    result["erc"] = {
                        "violation_count": erc.get("violation_count"),
                        "severity_counts": erc.get("severity_counts"),
                        "type_counts": erc.get("type_counts"),
                    }
                except Exception as erc_err:  # never let ERC break the write
                    result["erc"] = {"error": str(erc_err)}

            result.update(self._post_batch_audit(sch_path, params.get("audit", True)))

            warnings = self._kept_wire_warnings(sch_path, kept_wires) if placed else []
            warnings += self._pwr_flag_warnings(sch_path, locator, placed)
            if warnings:
                result["warnings"] = warnings
            return result

        except Exception as e:
            logger.error(f"Error in batch_connect: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    def batch_replace_net_labels(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Re-net many pins, deleting every label already on them.

        Identical to ``batch_connect`` with ``replace=True``, but the destructive
        part is the whole point of the call: at each pin every existing label --
        local, global or hierarchical, whatever its net -- is removed in the same
        write that places the new one, so the pin is never left on the old net
        beside the new label. Use it for a header or connector whose pins already
        carry labels; use ``batch_connect`` when the pins are bare.
        """
        logger.info("Batch replace net labels")
        if not params.get("schematicPath"):
            return {"success": False, "message": "schematicPath is required"}
        if not params.get("connections"):
            return {"success": False, "message": "connections is required"}
        merged = dict(params)
        merged["replace"] = True
        result = self.batch_connect(merged)
        if isinstance(result, dict):
            result["replaced"] = True
        return result

    def batch_rename_net_label(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Rename a net label everywhere on one sheet.

        Every ``label``, ``global_label`` or ``hierarchical_label`` whose text
        equals ``oldName`` is rewritten to ``newName`` in a single write. This
        changes label text only: power symbols are left alone (their net comes
        from the symbol, not a label), and a net that keeps other labels keeps
        them. Give ``reference`` and ``pin`` together to rename just the label
        sitting on that pin's endpoint.
        """
        logger.info("Batch rename net label")
        try:
            schematic_path = params.get("schematicPath")
            old_name = params.get("oldName")
            new_name = params.get("newName")
            label_type = params.get("labelType") or "all"
            reference = params.get("reference")
            pin = params.get("pin")
            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}
            if not old_name or not new_name:
                return {"success": False, "message": "oldName and newName are required"}
            kinds = {
                "all": (_SYM_LABEL, _SYM_GLOBAL_LABEL, _SYM_HIERARCHICAL_LABEL),
                "label": (_SYM_LABEL,),
                "global_label": (_SYM_GLOBAL_LABEL,),
                "hierarchical_label": (_SYM_HIERARCHICAL_LABEL,),
            }
            if label_type not in kinds:
                return {
                    "success": False,
                    "message": (
                        f"invalid labelType '{label_type}'; expected one of "
                        f"{sorted(kinds)}"
                    ),
                }
            wanted = kinds[label_type]

            scope = None
            if reference is not None or pin is not None:
                if reference is None or pin is None:
                    return {
                        "success": False,
                        "message": "reference and pin must be given together",
                    }
                loc = PinLocator().get_pin_location(
                    Path(schematic_path), reference, str(pin)
                )
                if loc is None:
                    return {
                        "success": False,
                        "message": f"Pin {pin} not found on {reference}",
                    }
                scope = (float(loc[0]), float(loc[1]))

            sch_path = Path(schematic_path)
            content, newline = read_text_preserve_newline(sch_path)
            sch_data = sexpdata.loads(content)

            renamed: List[Dict[str, Any]] = []
            for item in sch_data:
                if not (isinstance(item, list) and len(item) > 1):
                    continue
                if item[0] not in wanted or str(item[1]) != str(old_name):
                    continue
                at = next(
                    (
                        p
                        for p in item[1:]
                        if isinstance(p, list) and len(p) >= 3 and p[0] == _SYM_AT
                    ),
                    None,
                )
                if scope is not None:
                    if at is None:
                        continue
                    if (
                        abs(float(at[1]) - scope[0]) >= REPLACE_TOLERANCE_MM
                        or abs(float(at[2]) - scope[1]) >= REPLACE_TOLERANCE_MM
                    ):
                        continue
                item[1] = str(new_name)
                renamed.append(
                    {
                        "type": str(item[0]),
                        "x": float(at[1]) if at is not None else None,
                        "y": float(at[2]) if at is not None else None,
                    }
                )

            if renamed:
                write_text_atomic(sch_path, kicad_dumps(sch_data), newline)

            return {
                "success": True,
                "message": f"Renamed {len(renamed)} label(s): {old_name} -> {new_name}",
                "renamed": renamed,
                "count": len(renamed),
            }
        except Exception as e:
            logger.error(f"Error in batch_rename_net_label: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    @staticmethod
    def _kept_wire_warnings(sch_path, kept_wires) -> List[str]:
        """Warn when replace=True left a pin wired to a label of another net.

        replace does not remove a wire that ends on another pin (that pin's
        label stays) or on a global or hierarchical label. If the label there
        after the write names a different net, the pin is on both nets; say so
        instead of leaving it silent.
        """
        if not kept_wires:
            return []
        out: List[str] = []
        try:
            with open(sch_path, "r", encoding="utf-8") as f:
                data = sexpdata.loads(f.read())
            names: Dict[tuple, List[str]] = {}
            kinds = ("label", "global_label", "hierarchical_label")
            for item in data:
                if not (isinstance(item, list) and len(item) > 1 and str(item[0]) in kinds):
                    continue
                at = next((p for p in item[1:] if isinstance(p, list) and str(p[0]) == "at"), None)
                if at is not None:
                    key = (round(float(at[1]) * 10000), round(float(at[2]) * 10000))
                    names.setdefault(key, []).append(str(item[1]))
            for ref, pin, net, far in kept_wires:
                key = (round(far[0] * 10000), round(far[1] * 10000))
                others = sorted({n for n in names.get(key, []) if n != net})
                if others:
                    out.append(
                        f"{ref}.{pin}: replace kept the wire from this pin to "
                        f"({far[0]}, {far[1]}), where label {', '.join(others)} stays, "
                        f"so the pin is on {net} and {', '.join(others)}. Delete that wire "
                        "if the pin should be on only one net."
                    )
        except Exception as e:
            logger.warning(f"kept-wire check failed: {e}")
        return out

    @staticmethod
    def _pwr_flag_warnings(sch_path, locator, placed):
        """Warn about power nets that have no PWR_FLAG attached."""
        keywords = {
            "VCC",
            "VDD",
            "VIN",
            "VBUS",
            "VBAT",
            "GND",
            "AGND",
            "DGND",
            "PGND",
            "+5V",
            "+3V3",
            "+12V",
            "+3.3V",
            "+5.0V",
            "PWR",
            "POWER",
            "AVCC",
        }
        try:
            placed_nets = {p["net"] for p in placed}
            power_nets = {n for n in placed_nets if any(kw in n.upper() for kw in keywords)}
            if not power_nets:
                return []
            pwr_flag_nets: set = set()
            try:
                from skip import Schematic

                sch_obj = Schematic(str(sch_path))
                pwr_flag_refs = [
                    sym.property.Reference.value
                    for sym in getattr(sch_obj, "symbol", [])
                    if "PWR_FLAG" in (sym.lib_id.value if hasattr(sym, "lib_id") else "")
                    and hasattr(sym.property, "Reference")
                ]
                for pref in pwr_flag_refs:
                    ppin = locator.get_pin_location(sch_path, pref, "1")
                    if not ppin:
                        all_p = locator.get_all_symbol_pins(sch_path, pref) or {}
                        ppin = next(iter(all_p.values())) if all_p else None
                    if ppin:
                        for pl in placed:
                            if (
                                abs(pl["position"]["x"] - ppin[0]) < 0.5
                                and abs(pl["position"]["y"] - ppin[1]) < 0.5
                            ):
                                pwr_flag_nets.add(pl["net"])
            except Exception:
                pass
            missing = sorted(power_nets - pwr_flag_nets)
            if missing:
                # #523: the old text read as an instruction, and adding a flag
                # silences exactly the "power pin not driven" finding a rail
                # without a source should keep. Say what the flag does and when
                # it is the right tool; a power symbol is what joins a pin to
                # an existing rail.
                return [
                    f"Power nets without PWR_FLAG: {', '.join(missing)}. "
                    "A PWR_FLAG marks a net as driven and silences the "
                    '"power pin not driven" ERC; it belongs only where the rail '
                    "is genuinely supplied from off the sheet (a connector or "
                    "a battery). To tie a pin to an "
                    "existing rail, place that rail's power symbol on the pin."
                ]
        except Exception:
            pass
        return []

    def _auto_place_power_units(self, sch_path, connections) -> List[Dict[str, Any]]:
        """Place the explicit power unit of any multi-unit symbol missing it.

        Modern KiCad 74xx symbols put VCC/GND on a dedicated unit (74HC04 unit 7,
        for example); a connection to pin 7 or 14 then has no pin to attach to
        until that unit is on the sheet. Placing it next to the part's first
        placed unit keeps the power pins reachable.
        """
        try:
            text = Path(sch_path).read_text(encoding="utf-8")
        except Exception:
            return []
        idx = parse_pin_index(text)
        ref_libs = ref_lib_ids(text)
        placed_units, placed_pos = _scan_placed_units(text)

        # Only a reference with a connection on a power-unit pin actually needs
        # its power unit placed.
        need: List[str] = []
        for ref, pin_map in connections.items():
            if not isinstance(pin_map, dict):
                continue
            lib = ref_libs.get(ref)
            if not lib:
                continue
            pwr_unit = idx.get("power_unit", {}).get(lib)
            if not pwr_unit or pwr_unit in placed_units.get(ref, set()):
                continue
            for pin in pin_map:
                entry = idx["pins"].get((lib, str(pin)))
                if entry and entry["unit"] == pwr_unit:
                    need.append(ref)
                    break
        return self._place_power_units(sch_path, need, idx, ref_libs, placed_pos)

    def _auto_instantiate_power_units(self, sch_path, refs) -> List[Dict[str, Any]]:
        """Place the dedicated power unit of each ref in ``refs`` that lacks it.

        A multi-unit 74xx symbol keeps VCC/GND on a unit of its own (74HC04
        unit 7); a caller that places "the part" without naming a unit gets
        unit 1 alone, so the power pins have nowhere to land. This places the
        missing power unit beside the part's first placed unit. Only refs in
        ``refs`` (those placed without an explicit unit) are considered.
        """
        try:
            text = Path(sch_path).read_text(encoding="utf-8")
        except Exception:
            return []
        idx = parse_pin_index(text)
        ref_libs = ref_lib_ids(text)
        placed_units, placed_pos = _scan_placed_units(text)
        need = [
            ref
            for ref in refs
            if idx.get("power_unit", {}).get(ref_libs.get(ref))
            and idx["power_unit"][ref_libs[ref]] not in placed_units.get(ref, set())
        ]
        return self._place_power_units(sch_path, need, idx, ref_libs, placed_pos)

    def _place_power_units(self, sch_path, refs, idx, ref_libs, placed_pos):
        """Place the power unit of every ref in ``refs`` beside its first unit."""
        out: List[Dict[str, Any]] = []
        handler = getattr(self.iface, "handle_command", None)
        if handler is None:
            return out
        for ref in refs:
            lib = ref_libs.get(ref)
            pwr_unit = idx.get("power_unit", {}).get(lib) if lib else None
            if not lib or not pwr_unit:
                continue
            bx, by = placed_pos.get(ref, (100.0, 100.0))
            pos = {"x": round(bx, 4), "y": round(by + 33.02, 4)}
            rr = handler(
                "add_schematic_component",
                {
                    "schematicPath": str(sch_path),
                    "symbol": lib,
                    "reference": ref,
                    "unit": pwr_unit,
                    "position": pos,
                },
            ) or {}
            out.append(
                {
                    "reference": ref,
                    "unit": pwr_unit,
                    "position": pos,
                    "success": bool(rr.get("success")),
                }
            )
        return out

    def _net_direction_errors(self, sch_path, connections) -> List[str]:
        """Flag any net that ties two or more output / power_out pins together."""
        try:
            text = Path(sch_path).read_text(encoding="utf-8")
        except Exception:
            return []
        idx = parse_pin_index(text)
        ref_libs = ref_lib_ids(text)
        net_outs: Dict[str, List[str]] = {}
        for ref, pin_map in connections.items():
            if not isinstance(pin_map, dict):
                continue
            for pin, net in pin_map.items():
                if pin_type(idx, ref_libs, ref, str(pin)) in ("output", "power_out"):
                    net_outs.setdefault(str(net), []).append(f"{ref}.{pin}")
        return [
            f"net '{net}' ties {len(pins)} output pin(s): {', '.join(pins)}"
            for net, pins in sorted(net_outs.items())
            if len(pins) > 1
        ]

    def _auto_place_power_flags(self, sch_path, connections, locator) -> List[Dict[str, Any]]:
        """Attach a PWR_FLAG to each power net that has no power_out driver."""
        keywords = (
            "+3V3", "+5V", "+12V", "VCC", "VDD", "GND", "VBUS", "VBAT",
            "VIN", "AGND", "DGND", "+3.3V",
        )
        out: List[Dict[str, Any]] = []
        try:
            text = Path(sch_path).read_text(encoding="utf-8")
        except Exception:
            return out
        idx = parse_pin_index(text)
        ref_libs = ref_lib_ids(text)
        driven: set = set()
        net_pin: Dict[str, Tuple[float, float]] = {}
        for ref, pin_map in connections.items():
            if not isinstance(pin_map, dict):
                continue
            for pin, net in pin_map.items():
                n = str(net)
                if not any(k in n.upper() for k in keywords):
                    continue
                if pin_type(idx, ref_libs, ref, str(pin)) == "power_out":
                    driven.add(n)
                if n not in net_pin:
                    pos = locator.get_pin_location(sch_path, ref, str(pin))
                    if pos:
                        net_pin[n] = (float(pos[0]), float(pos[1]))
        handler = getattr(self.iface, "handle_command", None)
        if handler is None:
            return out
        for net, (x, y) in sorted(net_pin.items()):
            if net in driven:
                continue
            rr = handler(
                "add_schematic_component",
                {
                    "schematicPath": str(sch_path),
                    "symbol": "power:PWR_FLAG",
                    "position": {"x": x, "y": y},
                },
            ) or {}
            out.append(
                {
                    "net": net,
                    "position": {"x": x, "y": y},
                    "success": bool(rr.get("success")),
                }
            )
        return out

    def batch_add_and_connect(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Place multiple components and connect their pins in a single call."""
        logger.info("Batch add-and-connect: placing components and wiring nets")
        try:
            schematic_path = params.get("schematicPath")
            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}

            raw_components = params.get("components", [])
            if not raw_components:
                return {
                    "success": False,
                    "message": "components list is required and must be non-empty",
                }

            components_for_add = [
                {k: v for k, v in comp.items() if k != "nets"} for comp in raw_components
            ]
            add_params = {k: v for k, v in params.items() if k != "components"}
            add_params["components"] = components_for_add
            add_result = self.batch_add_components(add_params)

            # Nets follow each component by its position in the list, onto the
            # reference it was actually placed as: a power symbol sent as
            # "#PWR?" is placed as #PWRnn, and two of them must not share one
            # entry. A component that failed to place has no nets to wire.
            placed_as = {
                entry["index"]: entry["reference"] for entry in add_result.get("added", [])
            }
            nets_per_ref: Dict[str, Any] = {}
            for index, comp in enumerate(raw_components):
                if comp.get("nets") and index in placed_as:
                    nets_per_ref.setdefault(placed_as[index], {}).update(comp["nets"])

            connect_result: Dict[str, Any] = {
                "placed": [],
                "failed": [],
                "message": "no nets specified",
            }
            if nets_per_ref:
                connect_result = self.batch_connect(
                    {
                        "schematicPath": schematic_path,
                        "connections": nets_per_ref,
                        "labelType": params.get("labelType") or params.get("label_type") or "label",
                        "stubLength": params.get("stubLength") or 0,
                    }
                )

            add_errors = add_result.get("errors", [])
            conn_placed = connect_result.get("placed", [])
            conn_failed = connect_result.get("failed", [])

            return {
                "success": add_result.get("added_count", 0) > 0,
                "message": (
                    f"Placed {add_result.get('added_count', 0)} component(s)"
                    f"{' (' + str(len(add_errors)) + ' failed)' if add_errors else ''}, "
                    f"connected {len(conn_placed)} pin(s)"
                    f"{' (' + str(len(conn_failed)) + ' failed)' if conn_failed else ''}"
                ),
                "added_count": add_result.get("added_count", 0),
                "added": add_result.get("added", []),
                "connected_count": len(conn_placed),
                "connected": conn_placed,
                "placement_bbox": add_result.get("placement_bbox"),
                "errors": add_errors,
                "failed_connections": conn_failed,
                "warnings": connect_result.get("warnings", []),
            }

        except Exception as e:
            logger.error(f"Error in batch_add_and_connect: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    def batch_schematic_from_file(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Run a sequence of batch schematic operations described by a JSON file.

        Large netlists / placements are too big to carry in a single tool call,
        so this reads the script from disk. `scriptPath` points at a JSON file
        (a `.txt` holding JSON is fine too):

            {
              "paper": "A2",                       # optional: set sheet size first
              "clear": true,                       # optional: wipe all wires/labels first
              "delete": ["U1", ...],               # optional: refs (or {reference, ...})
              "components": [ {..batch_add_components entry..}, ... ],
              "moves": [ {"reference": "U10", "x": 260.0, "y": 165.1}, ... ],
              "connect": [                         # one or more passes, in order
                 {"labelType": "global_label", "stubLength": 0,
                  "connections": {"U5": {"1": "Q1"}, ...}},
                 {"labelType": "label", "connections": {"U5": {"10": "+3V3"}}}
              ],
              "no_connects": [ {"componentRef": "U3", "pinName": "15"}, ... ]
            }

        A single top-level "connections" (with optional "labelType"/"stubLength"/
        "replace") is accepted as shorthand for one connect pass. Returns compact
        counts and any failures rather than echoing every placed item.
        """
        import json

        logger.info("Batch schematic from file")
        try:
            schematic_path = params.get("schematicPath")
            script_path = params.get("scriptPath") or params.get("script_path")
            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}
            if not script_path:
                return {"success": False, "message": "scriptPath is required"}

            script_file = Path(script_path)
            if not script_file.is_file():
                return {"success": False, "message": f"script file not found: {script_path}"}
            try:
                data = json.loads(script_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError as je:
                return {"success": False, "message": f"invalid JSON in {script_path}: {je}"}
            if not isinstance(data, dict):
                return {"success": False, "message": "script root must be a JSON object"}

            summary: Dict[str, Any] = {"success": True, "steps": [], "failures": []}

            # Optional: set the sheet paper size first.
            paper = data.get("paper")
            if paper:
                try:
                    handler = getattr(self.iface, "handle_command", None)
                    if handler is not None:
                        pr = handler("set_schematic_paper", {"schematicPath": schematic_path, "paper": paper})
                        summary["steps"].append({"step": "paper", "success": (pr or {}).get("success")})
                    else:
                        summary["steps"].append({"step": "paper", "success": False, "message": "no dispatcher"})
                except Exception as pe:  # pragma: no cover - best effort
                    summary["steps"].append({"step": "paper", "success": False, "message": str(pe)})

            # Optional: wipe existing connectivity so a label-driven sheet can be
            # rebuilt from scratch. A previous run's stub wires end on global
            # labels, which neither replace=True nor component deletion removes,
            # so a re-placed pin would stay shorted to its old neighbour.
            if data.get("clear") or data.get("clear_connectivity"):
                try:
                    removed = _strip_connectivity(schematic_path)
                    summary["steps"].append(
                        {"step": "clear", "success": True, "removed": removed}
                    )
                except Exception as ce:  # pragma: no cover - best effort
                    summary["steps"].append(
                        {"step": "clear", "success": False, "message": str(ce)}
                    )
                    summary["success"] = False

            # Delete components (before add/connect so a delete-then-re-add is clean).
            deletes = data.get("delete") or data.get("deletes")
            if deletes:
                handler = getattr(self.iface, "handle_command", None)
                del_ok = 0
                del_failed: List[Dict[str, Any]] = []
                for entry in deletes:
                    if isinstance(entry, str):
                        ref, flags = entry, {}
                    elif isinstance(entry, dict):
                        ref = entry.get("reference") or entry.get("ref")
                        flags = entry
                    else:
                        continue
                    if not ref:
                        continue
                    if handler is None:
                        del_failed.append({"reference": ref, "error": "no dispatcher"})
                        continue
                    p = {"schematicPath": schematic_path, "reference": ref}
                    if "deleteAttachedLabels" in flags:
                        p["deleteAttachedLabels"] = flags["deleteAttachedLabels"]
                    if "unit" in flags:
                        p["unit"] = flags["unit"]
                    rr = handler("delete_schematic_component", p) or {}
                    if rr.get("success"):
                        del_ok += 1
                    else:
                        del_failed.append({"reference": ref, "error": rr.get("message")})
                summary["steps"].append(
                    {
                        "step": "delete",
                        "success": not del_failed,
                        "deleted": del_ok,
                        "failed": len(del_failed),
                    }
                )
                for f in del_failed:
                    summary["failures"].append({"step": "delete", "detail": f})
                if del_failed:
                    summary["success"] = False

            # Components
            components = data.get("components")
            if components:
                r = self.batch_add_components(
                    {
                        "schematicPath": schematic_path,
                        "components": components,
                        "auto_position_fields": data.get("auto_position_fields", True),
                        "origin_x": data.get("origin_x", 0),
                        "origin_y": data.get("origin_y", 0),
                    }
                )
                summary["steps"].append(
                    {
                        "step": "components",
                        "success": r.get("success"),
                        "added_count": r.get("added_count", 0),
                        "error_count": r.get("error_count", 0),
                    }
                )
                for err in r.get("errors", []) or []:
                    summary["failures"].append({"step": "components", "detail": err})
                if not r.get("success"):
                    summary["success"] = False

            # Moves (rigid translate of a symbol plus its attached labels/wires).
            moves = data.get("moves") or data.get("placements")
            if moves:
                handler = getattr(self.iface, "handle_command", None)
                if handler is None:
                    summary["steps"].append(
                        {"step": "moves", "success": False, "message": "no dispatcher"}
                    )
                    summary["success"] = False
                else:
                    rr = handler(
                        "batch_move_schematic_components",
                        {"schematicPath": schematic_path, "moves": moves},
                    ) or {}
                    # batch_move_schematic_components reports ``count``; the PCB
                    # variant reports ``moved``/``moved_count``. Accept all three
                    # so the step summary reflects what actually happened.
                    moved = rr.get("count")
                    if moved is None:
                        moved = rr.get("moved_count")
                    if moved is None:
                        moved = rr.get("moved", 0)
                    if isinstance(moved, list):
                        moved = len(moved)
                    summary["steps"].append(
                        {"step": "moves", "success": rr.get("success", True), "moved": moved}
                    )
                    for f in rr.get("failures", []) or rr.get("errors", []) or []:
                        summary["failures"].append({"step": "moves", "detail": f})
                    if rr.get("success") is False:
                        summary["success"] = False

            # Connect passes (one labelType / stubLength per pass).
            passes = data.get("connect")
            if passes is None and data.get("connections"):
                passes = [
                    {
                        "connections": data.get("connections"),
                        "labelType": data.get("labelType", "label"),
                        "stubLength": data.get("stubLength", 0),
                        "replace": data.get("replace", False),
                    }
                ]
            total_connected = 0
            for i, p in enumerate(passes or []):
                r = self.batch_connect(
                    {
                        "schematicPath": schematic_path,
                        "connections": p.get("connections"),
                        "labelType": p.get("labelType", "label"),
                        "stubLength": p.get("stubLength", 0),
                        "replace": p.get("replace", False),
                    }
                )
                placed = r.get("placed", []) or []
                failed = r.get("failed", []) or []
                total_connected += len(placed)
                summary["steps"].append(
                    {
                        "step": f"connect[{i}]",
                        "success": r.get("success"),
                        "labelType": p.get("labelType", "label"),
                        "connected": len(placed),
                        "failed": len(failed),
                    }
                )
                for f in failed:
                    summary["failures"].append({"step": f"connect[{i}]", "detail": f})
                if failed:
                    summary["success"] = False
            summary["connected_total"] = total_connected

            # No-connect flags
            no_connects = data.get("no_connects")
            if no_connects:
                r = self.batch_add_no_connects({"schematicPath": schematic_path, "pins": no_connects})
                summary["steps"].append(
                    {
                        "step": "no_connects",
                        "success": r.get("success"),
                        "placed": len(r.get("placed", []) or []),
                        "failed": len(r.get("failed", []) or []),
                    }
                )
                for f in r.get("failed", []) or []:
                    summary["failures"].append({"step": "no_connects", "detail": f})
                if not r.get("success"):
                    summary["success"] = False

            # Optional: mark power rails driven by placing a PWR_FLAG on each
            # power net that has power_in pins but no power_out driver, so ERC
            # stops reporting them undriven. Correct when the rail is fed from
            # off the sheet (a connector or a battery). Nets come from the
            # connect passes, since only they name the pins on each rail.
            if data.get("pwr_flags"):
                merged: Dict[str, Any] = {}
                for p in passes or []:
                    for ref, pm in (p.get("connections") or {}).items():
                        if isinstance(pm, dict):
                            merged.setdefault(ref, {}).update(pm)
                try:
                    flags = self._auto_place_power_flags(schematic_path, merged, PinLocator())
                    summary["steps"].append(
                        {"step": "pwr_flags", "success": True, "placed": len(flags)}
                    )
                    if flags:
                        summary["power_flags"] = flags
                except Exception as fe:  # never let a flag failure abort the run
                    summary["steps"].append(
                        {"step": "pwr_flags", "success": False, "message": str(fe)}
                    )

            # Post-step geometry audit (collisions / off-grid / out-of-bounds /
            # missing power units) unless disabled. Bounding boxes cannot
            # replace ERC, which is available via the optional "erc" flag.
            summary.update(self._post_batch_audit(schematic_path, data.get("audit", True)))

            # Optional integrated kicad-cli ERC at the end of the run.
            if data.get("erc") or data.get("run_erc"):
                try:
                    from commands.collision_detect import run_schematic_erc

                    erc = run_schematic_erc({"schematicPath": schematic_path})
                    summary["erc"] = {
                        "violation_count": erc.get("violation_count"),
                        "severity_counts": erc.get("severity_counts"),
                        "type_counts": erc.get("type_counts"),
                    }
                except Exception as erc_err:
                    summary["erc"] = {"error": str(erc_err)}

            summary["message"] = (
                f"script applied: {len(summary['steps'])} step(s), "
                f"{summary.get('connected_total', 0)} connection(s), "
                f"{len(summary['failures'])} failure(s)"
            )
            return summary

        except Exception as e:
            logger.error(f"Error in batch_schematic_from_file: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    def update_symbol_from_library(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Refresh lib_symbols cache entries from the symbol library."""
        from commands.update_symbol_from_library import update_symbol_from_library

        try:
            return update_symbol_from_library(params)
        except Exception as e:
            logger.error(f"Error in update_symbol_from_library: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}
