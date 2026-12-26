"""KiCAD MCP resources — Python port of the retired ``src/resources/*.ts``.

Every resource is a thin, read-only view over an engine command. The concrete
URIs the TypeScript layer advertised in ``resources/list`` are reproduced here,
including the parameterised ones (a template's own ``list`` entries) and the
composite views that stitch several commands together.

``list_resources()`` returns the entries for ``resources/list``;
``read_resource(uri, engine_call)`` returns ``{"text": ...}`` or
``{"blob": <base64>, "mimeType": ...}``.
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

EngineCall = Callable[[str, Dict[str, Any]], Dict[str, Any]]

JSON_MIME = "application/json"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _count_component_types(components: List[Dict[str, Any]]) -> Dict[str, int]:
    """Type histogram keyed on the first word of each component's value."""
    counts: Dict[str, int] = {}
    for component in components:
        value = str(component.get("value") or "")
        kind = value.split(" ")[0] if value else "Unknown"
        kind = kind or "Unknown"
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def _json(payload: Any) -> Dict[str, Any]:
    return {"text": json.dumps(payload), "mimeType": JSON_MIME}


def _failure(message: str, details: Any) -> Dict[str, Any]:
    return _json({"error": message, "details": details})


# --------------------------------------------------------------------------- #
# resource table
# --------------------------------------------------------------------------- #

# name, uri (or template), engine command, error text, static params
_SIMPLE: List[Dict[str, Any]] = [
    {"name": "project_info", "uri": "kicad://project/info", "command": "get_project_info",
     "error": "Failed to retrieve project information"},
    {"name": "project_properties", "uri": "kicad://project/properties", "command": "get_project_properties",
     "error": "Failed to retrieve project properties"},
    {"name": "project_files", "uri": "kicad://project/files", "command": "get_project_files",
     "error": "Failed to retrieve project files"},
    {"name": "project_status", "uri": "kicad://project/status", "command": "get_project_status",
     "error": "Failed to retrieve project status"},
    {"name": "board_info", "uri": "kicad://board/info", "command": "get_board_info",
     "error": "Failed to retrieve board information"},
    {"name": "layer_list", "uri": "kicad://board/layers", "command": "get_layer_list",
     "error": "Failed to retrieve layer list"},
    {"name": "component_list", "uri": "kicad://components", "command": "get_component_list",
     "error": "Failed to retrieve component list"},
    {"name": "component_placement", "uri": "kicad://components/placement", "command": "get_component_placement",
     "error": "Failed to retrieve component placement information"},
    {"name": "component_groups", "uri": "kicad://components/groups", "command": "get_component_groups",
     "error": "Failed to retrieve component groups"},
    {"name": "library_list", "uri": "kicad://libraries", "command": "get_library_list",
     "error": "Failed to retrieve library list"},
]

# name, template, advertised entries, command, param names taken from the URI
_TEMPLATES: List[Dict[str, Any]] = [
    {
        "name": "board_extents",
        "template": "kicad://board/extents/{unit}",
        "advertise": [("kicad://board/extents/mm", "Millimeters"),
                      ("kicad://board/extents/inch", "Inches")],
        "command": "get_board_extents",
        "params": {"unit": "mm"},
        "error": "Failed to retrieve board extents",
    },
    {
        "name": "board_2d_view",
        "template": "kicad://board/2d-view/{format}",
        "advertise": [("kicad://board/2d-view/png", "PNG Format"),
                      ("kicad://board/2d-view/jpg", "JPEG Format"),
                      ("kicad://board/2d-view/svg", "SVG Format")],
        "command": "get_board_2d_view",
        "params": {"format": "png"},
        "error": "Failed to retrieve 2D board view",
        "image": "2d",
    },
    {
        "name": "board_3d_view",
        "template": "kicad://board/3d-view/{angle}",
        "advertise": [("kicad://board/3d-view/isometric", "Isometric View"),
                      ("kicad://board/3d-view/top", "Top View"),
                      ("kicad://board/3d-view/bottom", "Bottom View")],
        "command": "get_board_3d_view",
        "params": {"angle": "isometric"},
        "error": "Failed to retrieve 3D board view",
        "image": "3d",
    },
    {
        "name": "component_library",
        "template": "kicad://components/{filter}/{library}",
        "advertise": [("kicad://components", "All Components")],
        "command": "get_component_library",
        "params": {"filter": "", "library": ""},
        "error": "Failed to retrieve component library",
    },
    {
        "name": "component_details",
        "template": "kicad://component/{reference}/details",
        "advertise": [],
        "command": "get_component_properties",
        "error": "Failed to retrieve details for component {reference}",
    },
    {
        "name": "component_connections",
        "template": "kicad://component/{reference}/connections",
        "advertise": [],
        "command": "get_component_connections",
        "error": "Failed to retrieve connections for component {reference}",
    },
    {
        "name": "component_visualization",
        "template": "kicad://component/{reference}/visualization",
        "advertise": [],
        "command": "get_component_visualization",
        "error": "Failed to generate visualization for component {reference}",
        "image": "png",
    },
    {
        "name": "library_component_details",
        "template": "kicad://library/component/{componentId}/{library}",
        "advertise": [],
        "command": "get_component_details",
        "error": "Failed to retrieve details for component {componentId}",
    },
    {
        "name": "component_footprint",
        "template": "kicad://footprint/{componentId}/{footprint}",
        "advertise": [],
        "command": "get_component_footprint",
        "error": "Failed to retrieve footprint for component {componentId}",
    },
    {
        "name": "component_symbol",
        "template": "kicad://symbol/{componentId}",
        "advertise": [],
        "command": "get_component_symbol",
        "error": "Failed to retrieve symbol for component {componentId}",
        "image": "svg-optional",
    },
    {
        "name": "component_3d_model",
        "template": "kicad://3d-model/{componentId}/{footprint}",
        "advertise": [],
        "command": "get_component_3d_model",
        "error": "Failed to retrieve 3D model for component {componentId}",
    },
]


def _compile(template: str) -> Tuple[re.Pattern[str], List[str]]:
    names: List[str] = []

    def replace(match: "re.Match[str]") -> str:
        names.append(match.group(1))
        return "([^/]+)"

    pattern = re.sub(r"\{(\w+)\}", replace, template)
    return re.compile("^" + pattern + "$"), names


for _spec in _TEMPLATES:
    _spec["regex"], _spec["param_names"] = _compile(_spec["template"])


def list_resources() -> List[Dict[str, Any]]:
    """Entries for resources/list, in the order the TypeScript layer served them."""
    entries: List[Dict[str, Any]] = []
    for spec in _SIMPLE:
        entries.append({"uri": spec["uri"], "name": spec["name"], "mimeType": JSON_MIME})
    entries.append({"uri": "kicad://project/summary", "name": "project_summary", "mimeType": JSON_MIME})
    entries.append({"uri": "kicad://board/statistics", "name": "board_statistics", "mimeType": JSON_MIME})
    for spec in _TEMPLATES:
        for uri, label in spec["advertise"]:
            entries.append({"uri": uri, "name": label, "mimeType": JSON_MIME})
    return entries


def _match(uri: str) -> Optional[Tuple[Dict[str, Any], Dict[str, str]]]:
    for spec in _SIMPLE:
        if spec["uri"] == uri:
            return spec, {}
    for spec in _TEMPLATES:
        match = spec["regex"].match(uri)
        if match:
            return spec, dict(zip(spec["param_names"], match.groups()))
    return None


# --------------------------------------------------------------------------- #
# composites
# --------------------------------------------------------------------------- #


def _project_summary(engine: EngineCall) -> Dict[str, Any]:
    info = engine("get_project_info", {})
    if info.get("success") is False:
        return _failure("Failed to generate project summary", info.get("errorDetails"))
    board = engine("get_board_info", {})
    if board.get("success") is False:
        return _failure("Failed to generate project summary", board.get("errorDetails"))
    components = engine("get_component_list", {})
    if components.get("success") is False:
        return _failure("Failed to generate project summary", components.get("errorDetails"))
    listed = components.get("components") or []
    return _json(
        {
            "project": info.get("project"),
            "board": {
                "size": board.get("size"),
                "layers": len(board.get("layers") or []),
                "title": board.get("title"),
            },
            "components": {"count": len(listed), "types": _count_component_types(listed)},
        }
    )


def _board_statistics(engine: EngineCall) -> Dict[str, Any]:
    board = engine("get_board_info", {})
    if board.get("success") is False:
        return _failure("Failed to generate board statistics", board.get("errorDetails"))
    components = engine("get_component_list", {})
    if components.get("success") is False:
        return _failure("Failed to generate board statistics", components.get("errorDetails"))
    nets = engine("get_nets_list", {})
    if nets.get("success") is False:
        return _failure("Failed to generate board statistics", nets.get("errorDetails"))
    listed = components.get("components") or []
    return _json(
        {
            "board": {
                "size": board.get("size"),
                "layers": len(board.get("layers") or []),
                "title": board.get("title"),
            },
            "components": {"count": len(listed), "types": _count_component_types(listed)},
            "nets": {"count": len(nets.get("nets") or [])},
        }
    )


# --------------------------------------------------------------------------- #
# read
# --------------------------------------------------------------------------- #


def read_resource(uri: str, engine: EngineCall) -> Dict[str, Any]:
    """Read one resource; never raises — failures become JSON error contents."""
    if uri == "kicad://project/summary":
        return _project_summary(engine)
    if uri == "kicad://board/statistics":
        return _board_statistics(engine)

    matched = _match(uri)
    if matched is None:
        return _failure(f"Unknown resource: {uri}", None)
    spec, from_uri = matched

    params: Dict[str, Any] = dict(spec.get("params") or {})
    params.update({k: v for k, v in from_uri.items() if v not in (None, "")})

    error_text = (spec.get("error") or f"Failed to read {uri}").format(**from_uri)
    image = spec.get("image")

    # 2D view accepts optional width/height/layers query parameters.
    if image == "2d":
        query = _query_params(uri)
        params["format"] = from_uri.get("format") or params.get("format") or "png"
        if query.get("width"):
            params["width"] = int(query["width"])
        if query.get("height"):
            params["height"] = int(query["height"])
        if query.get("layers"):
            params["layers"] = query["layers"].split(",")
    elif image == "3d":
        query = _query_params(uri)
        if query.get("width"):
            params["width"] = int(query["width"])
        if query.get("height"):
            params["height"] = int(query["height"])

    result = engine(spec["command"], params)
    if result.get("success") is False:
        return _failure(error_text, result.get("errorDetails"))

    if image == "2d":
        data = result.get("imageData")
        if params["format"] == "svg":
            return {"text": data, "mimeType": "image/svg+xml"}
        return {"blob": data, "mimeType": "image/jpeg" if params["format"] == "jpg" else "image/png"}
    if image == "3d":
        return {"blob": result.get("imageData"), "mimeType": "image/png"}
    if image == "png":
        return {"blob": result.get("imageData"), "mimeType": "image/png"}
    if image == "svg-optional" and result.get("svgData"):
        return {"text": result.get("svgData"), "mimeType": "image/svg+xml"}

    return _json(result)


def _query_params(uri: str) -> Dict[str, str]:
    if "?" not in uri:
        return {}
    query = uri.split("?", 1)[1]
    out: Dict[str, str] = {}
    for pair in query.split("&"):
        if "=" in pair:
            key, value = pair.split("=", 1)
            out[key] = value
    return out


def decode_blob(blob: Any) -> str:
    """Base64 text for BlobResourceContents (the engine may return bytes)."""
    if isinstance(blob, bytes):
        return base64.b64encode(blob).decode("ascii")
    if isinstance(blob, str):
        return blob
    return base64.b64encode(json.dumps(blob).encode("utf-8")).decode("ascii")
