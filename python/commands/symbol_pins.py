"""
Symbol pin discovery commands.

Read-only tools for inspecting a symbol's pins straight from the KiCad symbol
libraries, without needing a schematic loaded. Useful as a pre-flight step before
placing components and wiring nets (e.g. discover pin numbers/names before
connect_to_net). Complements ``get_schematic_pin_locations`` (which reports pin
coordinates only *after* a symbol has been placed on a schematic).

Tools:
  - list_symbol_pins:        pins for one symbol, read straight from the library file
  - batch_list_symbol_pins:  pins for many symbols in one call (+ body bounding box)
"""

import difflib
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from commands.dynamic_symbol_loader import DynamicSymbolLoader
from utils.sexpr_format import match_paren

logger = logging.getLogger("kicad_interface")

# Standard symmetric 2-pin passives that qualify for compact output in
# batch_list_symbol_pins (their pin detail is rarely needed when placing).
COMPACT_SYMBOLS = {
    "Device:R",
    "Device:R_Small",
    "Device:R_US",
    "Device:C",
    "Device:C_Small",
    "Device:C_Polarized",
    "Device:C_Polarized_Small",
    "Device:L",
    "Device:L_Small",
    "Device:LED",
    "Device:D",
    "Device:D_Zener",
    "Device:D_Schottky",
    "Device:Ferrite_Bead",
}

# Pin-envelope padding (mm) used to derive a symbol body bounding box (50 mil).
_BODY_PAD_MM = 1.27

# Matches a pin S-expression inside a symbol definition, capturing
# type, x, y, angle, name and number. The filler between the (at ...) form and
# the (name ...) / (number ...) children is tempered so a match can never run
# past the start of the next pin: a pin that omits its own name (or number)
# then simply fails to match instead of silently borrowing the next pin's.
_PIN_RE = re.compile(
    r"\(pin\s+(\S+)\s+\S+\s+\(at\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\)"
    r"(?:(?!\(pin\s).)*?"
    r'\(name\s+"([^"]*)"'
    r"(?:(?!\(pin\s).)*?"
    r'\(number\s+"([^"]*)"',
    re.DOTALL,
)

# Sub-symbol header inside a symbol definition: the trailing _<unit>_<bodystyle>
# distinguishes a multi-unit part's per-unit drawing (Name_1_1, Name_2_1, ...)
# from the unit-0 common drawing (Name_0_1).
_SUB_SYMBOL_RE = re.compile(r'\(symbol\s+"[^"]*_(\d+)_(\d+)"')

# Top-level symbol names in a .kicad_sym, excluding the Name_<unit>_<style> shards.
_LIB_SYMBOL_RE = re.compile(r'^\s*\(symbol "([^"_][^"]*)"', re.MULTILINE)


def _natural_key(value: str):
    """Sort key giving a natural order (1, 2, 10) instead of lexicographic (1, 10, 2)."""
    return tuple(
        int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value)
    )


def _iter_sub_symbol_spans(block: str) -> List[tuple]:
    """Return (unit, body_style, start, end) for each Name_<unit>_<style> sub-symbol.

    Pins live inside these sub-symbols; the unit lets a caller tell a multi-unit
    part's unit-1 pins from its unit-2 pins (unit 0 is the common drawing).
    """
    spans: List[tuple] = []
    for m in _SUB_SYMBOL_RE.finditer(block):
        end = match_paren(block, m.start())
        if end < 0:
            continue
        spans.append((int(m.group(1)), int(m.group(2)), m.start(), end + 1))
    return spans


def _library_symbol_names(lib_path: Any) -> List[str]:
    """Top-level symbol names in a resolved library file or .kicad_symdir directory."""
    path = Path(lib_path)
    if path.is_dir():
        return sorted(p.stem for p in path.glob("*.kicad_sym"))
    text = path.read_text(encoding="utf-8", errors="replace")
    names = _LIB_SYMBOL_RE.findall(text)
    return [n for n in names if not re.search(r"_\d+_\d+$", n)]


def _library_symbol_suggestions(lib_path: Any, symbol_name: str) -> List[str]:
    """Close symbol-name matches for a miss, or [] if the library cannot be read."""
    try:
        names = _library_symbol_names(lib_path)
    except Exception:
        return []
    return difflib.get_close_matches(symbol_name, names, n=5, cutoff=0.6)


def _known_library_names(loader: DynamicSymbolLoader) -> List[str]:
    """Nicknames of the .kicad_sym / .kicad_symdir libraries discoverable on this machine."""
    names = set()
    for lib_dir in loader.find_kicad_symbol_libraries():
        try:
            names.update(p.stem for p in lib_dir.glob("*.kicad_sym"))
            names.update(p.stem for p in lib_dir.glob("*.kicad_symdir"))
        except OSError:
            continue
    return sorted(names)


def _suggest_libraries(loader: DynamicSymbolLoader, library_name: str) -> List[str]:
    """Close library-nickname matches for a miss, or [] if discovery is unavailable."""
    try:
        names = _known_library_names(loader)
    except Exception:
        return []
    return difflib.get_close_matches(library_name, names, n=5, cutoff=0.6)


def _project_dir(schematic_path: Optional[str]) -> Optional[Path]:
    """Directory of the schematic — accepts a .kicad_sch file or a directory."""
    if not schematic_path:
        return None
    path = Path(schematic_path)
    return path if path.is_dir() else path.parent


def _parse_symbol_pins(
    loader: DynamicSymbolLoader, library_name: str, symbol_name: str
) -> List[Dict[str, Any]]:
    """Return pin data for a symbol read directly from its library file (no schematic needed).

    Each entry: {"number", "name", "type", "x", "y", "angle", "unit", "body_style"}
    where x/y/angle are in symbol-local coordinates (Y increases upward, per the
    KiCad library convention). "unit" is 0 for a symbol's common drawing and the
    unit number otherwise, so a multi-unit part's pins are attributable.

    Raises ValueError (carrying .suggestions) if the library or symbol cannot be
    found; suggestions list close symbol (or library) names.
    """
    block = loader.extract_symbol_from_library(library_name, symbol_name)
    if not block:
        try:
            lib_path = loader.find_library_file(library_name)
        except Exception:
            lib_path = None
        if lib_path is None:
            err = ValueError(f"Library '{library_name}' not found")
            err.suggestions = _suggest_libraries(loader, library_name)  # type: ignore[attr-defined]
        else:
            err = ValueError(f"Symbol '{library_name}:{symbol_name}' not found")
            err.suggestions = _library_symbol_suggestions(lib_path, symbol_name)  # type: ignore[attr-defined]
        raise err

    spans = _iter_sub_symbol_spans(block)
    pins: List[Dict[str, Any]] = []
    for m in _PIN_RE.finditer(block):
        unit, body_style = 0, 1
        for u, b, start, end in spans:
            if start <= m.start() < end:
                unit, body_style = u, b
                break
        pins.append(
            {
                "number": m.group(6),
                "name": m.group(5),
                "type": m.group(1),
                "x": float(m.group(2)),
                "y": float(m.group(3)),
                "angle": float(m.group(4)),
                "unit": unit,
                "body_style": body_style,
            }
        )
    return sorted(pins, key=lambda p: _natural_key(p["number"]))


def _body_bbox(pins: List[Dict[str, Any]]) -> Optional[Dict[str, float]]:
    """Bounding box of the pin envelope expanded by _BODY_PAD_MM on each side."""
    coords = [(p["x"], p["y"]) for p in pins if "x" in p]
    if not coords:
        return None
    xs = [c[0] for c in coords]
    ys = [c[1] for c in coords]
    return {
        "x_min": round(min(xs) - _BODY_PAD_MM, 4),
        "y_min": round(min(ys) - _BODY_PAD_MM, 4),
        "x_max": round(max(xs) + _BODY_PAD_MM, 4),
        "y_max": round(max(ys) + _BODY_PAD_MM, 4),
        "width": round(max(xs) - min(xs) + 2 * _BODY_PAD_MM, 4),
        "height": round(max(ys) - min(ys) + 2 * _BODY_PAD_MM, 4),
    }


class SymbolPinCommands:
    """Handlers for symbol pin discovery tools. Stateless; each call builds its own loader."""

    def list_symbol_pins(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """List pin numbers, names and types for one symbol, read from its library."""
        logger.info("Listing symbol pins from library")
        try:
            symbol_spec = params.get("symbol", "")
            schematic_path = params.get("schematicPath")

            if not symbol_spec or ":" not in symbol_spec:
                return {"success": False, "message": "symbol must be 'Library:SymbolName'"}

            library_name, symbol_name = symbol_spec.split(":", 1)
            project_path = _project_dir(schematic_path)
            loader = DynamicSymbolLoader(project_path=project_path)

            try:
                pins = _parse_symbol_pins(loader, library_name, symbol_name)
            except ValueError as e:
                return {
                    "success": False,
                    "message": str(e),
                    "suggestions": getattr(e, "suggestions", []),
                }

            return {
                "success": True,
                "symbol": symbol_spec,
                "pin_count": len(pins),
                "pins": pins,
            }

        except Exception as e:
            logger.error(f"Error listing symbol pins: {e}")
            return {"success": False, "message": str(e)}

    def batch_list_symbol_pins(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """List pins (+ body bounding box) for multiple symbols in a single call."""
        logger.info("Batch listing symbol pins")
        try:
            symbols = params.get("symbols", [])
            schematic_path = params.get("schematicPath")
            compact = bool(params.get("compact", False))

            if not symbols:
                return {"success": False, "message": "symbols list is required"}

            project_path = _project_dir(schematic_path)
            loader = DynamicSymbolLoader(project_path=project_path)
            results: Dict[str, Any] = {}
            errors: Dict[str, Any] = {}

            for symbol_spec in symbols:
                if ":" not in symbol_spec:
                    errors[symbol_spec] = "symbol must be 'Library:SymbolName'"
                    continue
                library_name, symbol_name = symbol_spec.split(":", 1)
                try:
                    pins = _parse_symbol_pins(loader, library_name, symbol_name)
                except ValueError as e:
                    errors[symbol_spec] = {
                        "message": str(e),
                        "suggestions": getattr(e, "suggestions", []),
                    }
                    continue

                body_bbox = _body_bbox(pins)
                is_symmetric_2pin = len(pins) == 2 and (
                    symbol_spec in COMPACT_SYMBOLS
                    or all(p.get("type", "") == "passive" for p in pins)
                )
                if compact and is_symmetric_2pin:
                    results[symbol_spec] = {
                        "pin_count": len(pins),
                        "body_bbox": body_bbox,
                        "is_symmetric": True,
                        "compact": True,
                        "note": "Pin detail omitted (compact mode, symmetric 2-pin passive). "
                        "Set compact=false to see individual pin coords.",
                    }
                else:
                    results[symbol_spec] = {
                        "pins": pins,
                        "pin_count": len(pins),
                        "body_bbox": body_bbox,
                    }

            return {
                "success": len(errors) == 0,
                "symbols": results,
                "errors": errors if errors else None,
            }

        except Exception as e:
            logger.error(f"Error in batch_list_symbol_pins: {e}")
            return {"success": False, "message": str(e)}
