"""Batch PCB primitive drawing (lines, rectangles, circles, arcs, polylines).

One tool, ``add_board_primitives``, draws a batch of graphic primitives on a
single PCB layer: silkscreen (``F.SilkS`` / ``B.SilkS``), fabrication
(``F.Fab``), copper (``F.Cu``), ``Edge.Cuts``, ... The layer is the batch's
container -- every primitive in the request lands on it, so a caller never
repeats the layer per item.

Request shape (lengths in ``unit``, default mm)::

    {
      "layer": "F.SilkS",
      "unit": "mm",
      "width": 0.2,          # default stroke width for the batch, 0.2..10 mm
      "filled": false,       # default fill for closed shapes
      "primitives": [
        {"type": "line",   "start": {"x": 0, "y": 0}, "end": {"x": 10, "y": 0}},
        {"type": "rect",   "x": 0, "y": 0, "width": 5, "height": 3},
        {"type": "circle", "center": {"x": 5, "y": 5}, "radius": 2},
        {"type": "arc",    "center": {"x": 5, "y": 5}, "radius": 2,
                           "start_angle": 0, "end_angle": 90},
        {"type": "poly",   "points": [{"x": 0, "y": 0}, {"x": 4, "y": 0},
                                      {"x": 4, "y": 2}], "closed": false}
      ]
    }

Only the attributes documented in the tool schema are honoured; unknown keys
are ignored. ``normalize_primitives`` performs all validation and unit
conversion so the SWIG (pcbnew) and IPC (kipy) back ends share one code path.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

import pcbnew

logger = logging.getLogger("kicad_interface")

# A stroke narrower than this is invisible on fab/silkscreen; wider than this is
# not a graphic line any more. The tool advertises the same window.
MIN_STROKE_MM = 0.2
MAX_STROKE_MM = 10.0

_NM_PER_MM = 1_000_000
_MM_PER_UNIT = {"mm": 1.0, "mil": 0.0254, "inch": 25.4}

# Accepted spellings -> (canonical type, default closed?)
_TYPE_ALIASES = {
    "line": ("line", False),
    "segment": ("line", False),
    "rect": ("rect", True),
    "rectangle": ("rect", True),
    "circle": ("circle", True),
    "arc": ("arc", False),
    "poly": ("poly", False),
    "polyline": ("poly", False),
    "polygon": ("poly", True),
}


class PrimitiveError(ValueError):
    """A batch request that cannot be drawn. The message is user-facing."""


# --------------------------------------------------------------------------- #
# validation / normalisation (shared by SWIG and IPC back ends)
# --------------------------------------------------------------------------- #


def _mm_factor(unit: Any) -> float:
    try:
        return _MM_PER_UNIT[unit]
    except (KeyError, TypeError):
        raise PrimitiveError(
            f"unit must be one of {', '.join(sorted(_MM_PER_UNIT))}, got {unit!r}"
        )


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PrimitiveError(f"{what} must be a number, got {value!r}")
    return float(value)


def _point_mm(value: Any, factor: float, what: str) -> Tuple[float, float]:
    if not isinstance(value, dict):
        raise PrimitiveError(f"{what} must be an object with x and y")
    return (
        _number(value.get("x"), f"{what}.x") * factor,
        _number(value.get("y"), f"{what}.y") * factor,
    )


def _check_stroke(stroke_mm: float) -> float:
    if stroke_mm < MIN_STROKE_MM or stroke_mm > MAX_STROKE_MM:
        raise PrimitiveError(
            f"stroke width must be between {MIN_STROKE_MM} and {MAX_STROKE_MM} mm, "
            f"got {stroke_mm:g}"
        )
    return stroke_mm


def _rect_corner_mm(
    prim: Dict[str, Any], factor: float, width_mm: float, height_mm: float
) -> Tuple[float, float]:
    """Top-left corner of a rectangle from x/y (top-left) or center/position."""
    if prim.get("x") is not None and prim.get("y") is not None:
        return (
            _number(prim["x"], "x") * factor,
            _number(prim["y"], "y") * factor,
        )
    for key in ("center", "position"):
        if isinstance(prim.get(key), dict):
            cx, cy = _point_mm(prim[key], factor, key)
            return (cx - width_mm / 2.0, cy - height_mm / 2.0)
    raise PrimitiveError("rect needs x/y (top-left) or center")


def _circle_center_mm(prim: Dict[str, Any], factor: float) -> Tuple[float, float]:
    """Centre of a circle/arc from center/position or x/y."""
    for key in ("center", "position"):
        if isinstance(prim.get(key), dict):
            return _point_mm(prim[key], factor, key)
    if prim.get("x") is not None and prim.get("y") is not None:
        return (
            _number(prim["x"], "x") * factor,
            _number(prim["y"], "y") * factor,
        )
    raise PrimitiveError("needs center or x/y")


def _normalise_primitive(
    prim: Any, factor: float, default_stroke_mm: float, default_filled: bool
) -> Dict[str, Any]:
    if not isinstance(prim, dict):
        raise PrimitiveError("must be an object")

    raw_type = prim.get("type")
    if not isinstance(raw_type, str) or not raw_type.strip():
        raise PrimitiveError("type is required")
    alias = _TYPE_ALIASES.get(raw_type.strip().lower())
    if alias is None:
        raise PrimitiveError(
            f"unsupported type {raw_type!r}; expected one of "
            "line, rect, circle, arc, poly"
        )
    ptype, default_closed = alias

    raw_stroke = prim.get("strokeWidth")
    if raw_stroke is None:
        stroke_mm = default_stroke_mm
    else:
        stroke_mm = _check_stroke(_number(raw_stroke, "strokeWidth") * factor)

    result: Dict[str, Any] = {"type": ptype, "stroke_mm": stroke_mm}

    if ptype == "line":
        result["start_mm"] = _point_mm(prim.get("start"), factor, "start")
        result["end_mm"] = _point_mm(prim.get("end"), factor, "end")
        result["filled"] = False

    elif ptype == "rect":
        width_mm = _number(prim.get("width"), "width") * factor
        height_mm = _number(prim.get("height"), "height") * factor
        if width_mm <= 0 or height_mm <= 0:
            raise PrimitiveError("rect width and height must be positive")
        result.update(
            corner_mm=_rect_corner_mm(prim, factor, width_mm, height_mm),
            width_mm=width_mm,
            height_mm=height_mm,
            filled=bool(prim.get("filled", default_filled)),
        )

    elif ptype == "circle":
        radius_mm = _number(prim.get("radius"), "radius") * factor
        if radius_mm <= 0:
            raise PrimitiveError("circle radius must be positive")
        result.update(
            center_mm=_circle_center_mm(prim, factor),
            radius_mm=radius_mm,
            filled=bool(prim.get("filled", default_filled)),
        )

    elif ptype == "arc":
        radius_mm = _number(prim.get("radius"), "radius") * factor
        if radius_mm <= 0:
            raise PrimitiveError("arc radius must be positive")
        result.update(
            center_mm=_circle_center_mm(prim, factor),
            radius_mm=radius_mm,
            start_angle=_number(prim.get("start_angle", 0), "start_angle"),
            end_angle=_number(prim.get("end_angle", 90), "end_angle"),
            filled=False,
        )

    else:  # poly
        points = prim.get("points")
        if not isinstance(points, list) or len(points) < 2:
            raise PrimitiveError("poly needs at least 2 points")
        result.update(
            points_mm=[_point_mm(p, factor, "points[]") for p in points],
            closed=bool(prim.get("closed", default_closed)),
            filled=bool(prim.get("filled", default_filled)),
        )
    return result


def normalize_primitives(params: Dict[str, Any]) -> Dict[str, Any]:
    """Validate a batch request and return it with every length in millimetres.

    Raises :class:`PrimitiveError` (with a user-facing message) on the first
    invalid input, so both back ends can report the same, precise error.
    """
    if not isinstance(params, dict):
        raise PrimitiveError("params must be an object")

    layer = params.get("layer")
    if not isinstance(layer, str) or not layer.strip():
        raise PrimitiveError("layer is required (e.g. F.SilkS, B.SilkS, F.Fab)")

    unit = params.get("unit") or "mm"
    factor = _mm_factor(unit)

    raw_default = params.get("width")
    if raw_default is None:
        default_stroke_mm = MIN_STROKE_MM
    else:
        default_stroke_mm = _check_stroke(_number(raw_default, "width") * factor)

    default_filled = bool(params.get("filled", False))

    primitives = params.get("primitives")
    if not isinstance(primitives, list) or not primitives:
        raise PrimitiveError("primitives must be a non-empty list")

    normalised: List[Dict[str, Any]] = []
    for index, prim in enumerate(primitives):
        try:
            normalised.append(
                _normalise_primitive(prim, factor, default_stroke_mm, default_filled)
            )
        except PrimitiveError as exc:
            raise PrimitiveError(f"primitives[{index}]: {exc}")

    return {"layer": layer.strip(), "unit": unit, "primitives": normalised}


def _nm(mm_value: float) -> int:
    return int(round(mm_value * _NM_PER_MM))


# --------------------------------------------------------------------------- #
# layer resolution
# --------------------------------------------------------------------------- #
#
# KiCad 10 renamed the default technical-layer names ("F.SilkS" -> "F.Silkscreen",
# "Dwgs.User" -> "User.Drawings", "F.CrtYd" -> "F.Courtyard", ...). A board's
# stored layer names decide what ``GetLayerID`` accepts, so a fresh board only
# knows the new spelling while callers and older boards use the legacy one.
# Resolve either spelling by comparing the normalised name (dots, spaces and
# case removed) through the small legacy<->modern alias table below.

_LAYER_NAME_ALIASES = {
    "fsilks": "fsilkscreen",
    "fsilkscreen": "fsilks",
    "bsilks": "bsilkscreen",
    "bsilkscreen": "bsilks",
    "fcrtyd": "fcourtyard",
    "fcourtyard": "fcrtyd",
    "bcrtyd": "bcourtyard",
    "bcourtyard": "bcrtyd",
    "dwgsuser": "userdrawings",
    "userdrawings": "dwgsuser",
    "cmtsuser": "usercomments",
    "usercomments": "cmtsuser",
    "eco1user": "usereco1",
    "usereco1": "eco1user",
    "eco2user": "usereco2",
    "usereco2": "eco2user",
    "fadhes": "fadhesive",
    "fadhesive": "fadhes",
    "badhes": "badhesive",
    "badhesive": "badhes",
}


def _layer_key(name: str) -> str:
    """Normalise a layer name for alias comparison ('F.SilkS' -> 'fsilks')."""
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def resolve_swig_layer_id(board: Any, name: str) -> int:
    """Resolve a layer name to a pcbnew layer id, tolerating KiCad 10 renames.

    Returns the layer id, or -1 when neither the exact name nor its legacy/modern
    alias exists on the board.
    """
    try:
        layer_id = board.GetLayerID(name)
    except Exception:  # noqa: BLE001 - unknown names may raise on some builds
        layer_id = -1
    if isinstance(layer_id, int) and layer_id >= 0:
        return layer_id

    target = _LAYER_NAME_ALIASES.get(_layer_key(name), _layer_key(name))
    try:
        layer_count = int(pcbnew.PCB_LAYER_ID_COUNT)
    except (TypeError, ValueError):
        layer_count = 0
    if layer_count <= 1:  # 1 is what a Mock reports; use KiCad's real count.
        layer_count = 128
    for candidate in range(layer_count):
        try:
            layer_name = board.GetLayerName(candidate)
        except Exception:  # noqa: BLE001 - ids outside the board's range
            continue
        if layer_name and _layer_key(layer_name) == target:
            return candidate
    return -1


# --------------------------------------------------------------------------- #
# SWIG (pcbnew) back end
# --------------------------------------------------------------------------- #


class BoardPrimitiveCommands:
    """Draws batches of graphic primitives on the SWIG copy of the board."""

    def __init__(self, board: Optional[pcbnew.BOARD] = None):
        self.board = board

    def add_board_primitives(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Draw every primitive in ``params`` on the batch's layer."""
        try:
            if not self.board:
                return {
                    "success": False,
                    "message": "No board is loaded",
                    "errorDetails": "Load or create a board first",
                }

            try:
                spec = normalize_primitives(params)
            except PrimitiveError as exc:
                return {
                    "success": False,
                    "message": str(exc),
                    "errorDetails": "Invalid primitive batch",
                }

            layer_id = resolve_swig_layer_id(self.board, spec["layer"])
            if layer_id < 0:
                return {
                    "success": False,
                    "message": "Invalid layer",
                    "errorDetails": f"Layer '{spec['layer']}' does not exist on this board",
                }

            items: List[Dict[str, Any]] = []
            for prim in spec["primitives"]:
                items.extend(self._draw(prim, layer_id))

            return {
                "success": True,
                "message": f"Drew {len(items)} item(s) on {spec['layer']}",
                "layer": spec["layer"],
                "count": len(items),
                "items": items,
            }
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller
            logger.error(f"Error adding board primitives: {exc}")
            return {
                "success": False,
                "message": "Failed to add board primitives",
                "errorDetails": str(exc),
            }

    # -- per-primitive drawing -------------------------------------------- #

    def _draw(self, prim: Dict[str, Any], layer_id: int) -> List[Dict[str, Any]]:
        ptype = prim["type"]
        if ptype == "line":
            self._add_segment(prim["start_mm"], prim["end_mm"], layer_id, prim["stroke_mm"])
            return [{"type": "line"}]
        if ptype == "rect":
            self._add_rect(prim, layer_id)
            return [{"type": "rect"}]
        if ptype == "circle":
            self._add_circle(prim, layer_id)
            return [{"type": "circle"}]
        if ptype == "arc":
            self._add_arc(prim, layer_id)
            return [{"type": "arc"}]

        points = prim["points_mm"]
        if prim["closed"] or prim["filled"]:
            self._add_polygon(points, layer_id, prim["stroke_mm"], prim["filled"])
            return [{"type": "polygon"}]
        # An open polyline is drawn as one segment per edge; report each edge so
        # the batch's ``count`` equals the number of board items created.
        segments: List[Dict[str, Any]] = []
        for start, end in zip(points, points[1:]):
            self._add_segment(start, end, layer_id, prim["stroke_mm"])
            segments.append({"type": "polyline"})
        return segments

    @staticmethod
    def _vec(point: Tuple[float, float]):
        return pcbnew.VECTOR2I(_nm(point[0]), _nm(point[1]))

    def _new_shape(self, shape_type, layer_id: int, stroke_mm: float):
        shape = pcbnew.PCB_SHAPE(self.board)
        shape.SetShape(shape_type)
        shape.SetLayer(layer_id)
        shape.SetWidth(_nm(stroke_mm))
        return shape

    def _add_segment(
        self,
        start: Tuple[float, float],
        end: Tuple[float, float],
        layer_id: int,
        stroke_mm: float,
    ):
        seg = self._new_shape(pcbnew.SHAPE_T_SEGMENT, layer_id, stroke_mm)
        seg.SetStart(self._vec(start))
        seg.SetEnd(self._vec(end))
        self.board.Add(seg)
        return seg

    def _add_rect(self, prim: Dict[str, Any], layer_id: int):
        shape = self._new_shape(pcbnew.SHAPE_T_RECT, layer_id, prim["stroke_mm"])
        x, y = prim["corner_mm"]
        shape.SetStart(pcbnew.VECTOR2I(_nm(x), _nm(y)))
        shape.SetEnd(
            pcbnew.VECTOR2I(_nm(x + prim["width_mm"]), _nm(y + prim["height_mm"]))
        )
        shape.SetFilled(prim["filled"])
        self.board.Add(shape)
        return shape

    def _add_circle(self, prim: Dict[str, Any], layer_id: int):
        shape = self._new_shape(pcbnew.SHAPE_T_CIRCLE, layer_id, prim["stroke_mm"])
        cx, cy = prim["center_mm"]
        radius = prim["radius_mm"]
        shape.SetCenter(pcbnew.VECTOR2I(_nm(cx), _nm(cy)))
        shape.SetEnd(pcbnew.VECTOR2I(_nm(cx + radius), _nm(cy)))
        shape.SetFilled(prim["filled"])
        self.board.Add(shape)
        return shape

    def _add_arc(self, prim: Dict[str, Any], layer_id: int):
        shape = self._new_shape(pcbnew.SHAPE_T_ARC, layer_id, prim["stroke_mm"])
        cx, cy = prim["center_mm"]
        radius = prim["radius_mm"]
        a0 = math.radians(prim["start_angle"])
        a1 = math.radians(prim["end_angle"])
        shape.SetCenter(pcbnew.VECTOR2I(_nm(cx), _nm(cy)))
        shape.SetStart(
            pcbnew.VECTOR2I(_nm(cx + radius * math.cos(a0)), _nm(cy + radius * math.sin(a0)))
        )
        shape.SetEnd(
            pcbnew.VECTOR2I(_nm(cx + radius * math.cos(a1)), _nm(cy + radius * math.sin(a1)))
        )
        self.board.Add(shape)
        return shape

    def _add_polygon(
        self,
        points: List[Tuple[float, float]],
        layer_id: int,
        stroke_mm: float,
        filled: bool,
    ):
        shape = self._new_shape(pcbnew.SHAPE_T_POLY, layer_id, stroke_mm)
        poly_set = pcbnew.SHAPE_POLY_SET()
        poly_set.NewOutline()
        for x, y in points:
            poly_set.Append(_nm(x), _nm(y))
        shape.SetPolyShape(poly_set)
        shape.SetFilled(filled)
        self.board.Add(shape)
        return shape
