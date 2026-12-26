#!/usr/bin/env python3
"""KiCAD MCP server — Python implementation.

This is the MCP front end, written in Python. It serves the full tool surface
(263 tools) over MCP stdio and dispatches every call into
``KiCADInterface.handle_command`` — the same engine the JSON-RPC worker used, so
the KiCad work is unchanged.

Tool definitions come from ``python/schemas/tool_schemas_mcp.json`` (captured
from the retired TypeScript front end), categories from
``python/schemas/tool_categories.json``.

What the Python front end implements itself, rather than delegating:

* the four parameter translations of ``tool-aliases.ts`` (``add_zone`` ->
  ``add_copper_pour``, ``export_position_file`` -> ``export_pos``,
  ``export_vrml`` -> ``export_3d_cli``, ``replace_component`` ->
  ``edit_component``);
* the discovery and toolbox tools (``search_tools``, ``list_tool_categories``,
  ``get_category_tools``, ``list_toolboxes``, ``open_toolbox``,
  ``close_toolbox``);
* the open parts-registry tools (``search_parts_registry``,
  ``get_registry_part``, ``download_registry_part``) in ``parts_registry.py``.

Environment:

* ``KICAD_MCP_TOOLBOXES`` — ``unset``/``all`` exposes every tool; ``core``
  exposes the core set plus the toolbox controls; a comma list such as
  ``core,board,routing`` opens those toolboxes at start.
* ``KICAD_MCP_SERVER_VERSION`` — overrides the reported version.

Run: ``python python/mcp_server.py`` (stdio transport).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import anyio  # noqa: E402
import mcp.types as types  # noqa: E402
from mcp.server.lowlevel import NotificationOptions, Server  # noqa: E402
from mcp.server.stdio import stdio_server  # noqa: E402

from kicad_interface import KiCADInterface  # noqa: E402

# Deliberately unambiguous module names: the engine puts its own directories on
# sys.path, and the repo root has a ``resources/`` directory, so a module named
# ``resources`` resolves to the wrong thing.
import mcp_prompts as prompts_module  # noqa: E402
import mcp_resources as resources_module  # noqa: E402
import operating_mode  # noqa: E402
import parts_registry  # noqa: E402

logger = logging.getLogger("kicad_mcp_server")

SERVER_NAME = "kicad-mcp-server"
DEFAULT_VERSION = "2.10.0"
SCHEMA_FILE = _HERE / "schemas" / "tool_schemas_mcp.json"
CATEGORY_FILE = _HERE / "schemas" / "tool_categories.json"
TOOLBOXES_ENV = "KICAD_MCP_TOOLBOXES"

# Visible only in toolbox mode: with every tool visible there is nothing to open.
TOOLBOX_CONTROLS = ("list_toolboxes", "open_toolbox", "close_toolbox")
# Visible only when every tool is; in toolbox mode list_toolboxes covers them.
CATEGORY_BROWSERS = ("list_tool_categories", "get_category_tools")


# --------------------------------------------------------------------------- #
# tool definitions
# --------------------------------------------------------------------------- #


def _server_version() -> str:
    override = os.environ.get("KICAD_MCP_SERVER_VERSION")
    if override:
        return override
    package_json = _HERE.parent / "package.json"
    try:
        return json.loads(package_json.read_text(encoding="utf-8"))["version"]
    except Exception:
        return DEFAULT_VERSION


def _load_tool_definitions() -> Dict[str, Dict[str, Any]]:
    tools = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    return {tool["name"]: tool for tool in tools}


def _open_free_form_maps(schema: Any) -> Any:
    """Rewrite schema-valued ``additionalProperties`` to boolean ``true``.

    A free-form map argument (batch_connect's ``connections``, batch_move's
    ``moves``, batch_edit's ``components``, ...) is an object whose only shape
    comes from ``additionalProperties``. Some MCP clients — and the
    function-schema format they build from the tool list — cannot express that
    and re-emit the object closed (``properties: {}`` plus
    ``additionalProperties: false``), so the map reaches the server empty and
    the call fails with "connections must be a dict". An explicit boolean
    ``additionalProperties: true`` is passed through untouched by those
    clients, so the map survives. Recurses through the whole schema.
    """
    if isinstance(schema, dict):
        return {
            key: (
                True
                if key == "additionalProperties" and isinstance(value, dict)
                else _open_free_form_maps(value)
            )
            for key, value in schema.items()
        }
    if isinstance(schema, list):
        return [_open_free_form_maps(item) for item in schema]
    return schema


def _load_categories() -> Dict[str, Any]:
    return json.loads(CATEGORY_FILE.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# toolboxes (parity with the retired toolboxes.ts)
# --------------------------------------------------------------------------- #


def _normalise(name: str) -> str:
    return name.strip().lower().replace("-", "_")


class ToolboxManager:
    """Decides which tools the client sees, and opens/closes toolboxes."""

    def __init__(self, tools: Dict[str, Dict[str, Any]], categories: Dict[str, Any]):
        self._tools = tools
        self._categories = categories["categories"]
        self._core = list(categories["core"])
        self._by_name = {_normalise(c["name"]): c for c in self._categories}
        mode, preload, unknown = self._parse(os.environ.get(TOOLBOXES_ENV))
        self.mode = mode
        self.unknown = unknown
        self._open = set(preload)
        # Operating mode (readonly / manufacturing) hides tools outright.
        self.operating_mode, self.unrecognised_mode = operating_mode.mode_from_env()

    def _parse(self, raw: Optional[str]) -> Tuple[str, List[str], List[str]]:
        names = [n.strip() for n in (raw or "").split(",") if n.strip()]
        if not names or any(n.lower() == "all" for n in names):
            return "all", [], []
        preload: List[str] = []
        unknown: List[str] = []
        for name in names:
            if name.lower() == "core":
                continue
            category = self._by_name.get(_normalise(name))
            if category is None:
                unknown.append(name)
            elif category["name"] not in preload:
                preload.append(category["name"])
        return "toolboxes", preload, unknown

    @property
    def toolbox_mode(self) -> bool:
        return self.mode == "toolboxes"

    def is_open(self, toolbox: str) -> bool:
        return self.mode == "all" or toolbox in self._open

    def open_toolboxes(self) -> List[str]:
        return [c["name"] for c in self._categories if self.is_open(c["name"])]

    def visible_names(self) -> List[str]:
        if self.mode == "all":
            # With every tool visible there is nothing to open, so the toolbox
            # controls stay hidden (parity with the retired toolboxes.ts).
            return sorted(name for name in self._tools if name not in TOOLBOX_CONTROLS)
        visible = set(self._core) | {"search_tools"} | set(TOOLBOX_CONTROLS)
        for category in self._categories:
            if self.is_open(category["name"]):
                visible.update(category["tools"])
        return sorted(
            name
            for name in visible
            if name in self._tools and self.allowed(name)
        )

    def allowed(self, name: str) -> bool:
        """Whether the operating mode lets a client see and call `name`."""
        return operating_mode.allowed_in_mode(name, self.operating_mode)

    def change(self, names: List[str], opening: bool) -> Tuple[List[str], List[str], List[str]]:
        """Open or close toolboxes. Returns (changed, unchanged, unknown)."""
        changed: List[str] = []
        unchanged: List[str] = []
        unknown: List[str] = []
        for name in names:
            category = self._by_name.get(_normalise(name))
            if category is None:
                unknown.append(name)
                continue
            target = category["name"]
            already = target in self._open
            if already == opening:
                unchanged.append(target)
                continue
            if opening:
                self._open.add(target)
            else:
                self._open.discard(target)
            changed.append(target)
        return changed, unchanged, unknown

    def toolbox_report(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": category["name"],
                "description": category["description"],
                "open": self.is_open(category["name"]),
                "tool_count": len(category["tools"]),
                "tools": list(category["tools"]),
            }
            for category in self._categories
        ]


# --------------------------------------------------------------------------- #
# parameter translations (parity with tool-aliases.ts)
# --------------------------------------------------------------------------- #

_MM_PER_UNIT = {"mm": 1.0, "mil": 0.0254, "inch": 25.4}


def _drop_undefined(mapping: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in mapping.items() if v is not None}


def _add_zone_to_copper_pour(params: Dict[str, Any]) -> Dict[str, Any]:
    """add_zone -> add_copper_pour (clearance/minWidth converted to mm)."""
    unit = params.get("unit", "mm")
    factor = _MM_PER_UNIT.get(unit, 1.0)

    def to_mm(value: Any) -> Any:
        return None if value is None else value * factor

    points = params.get("points") or []
    return _drop_undefined(
        {
            "layer": params.get("layer"),
            "net": params.get("net"),
            "outline": [{"x": pt.get("x"), "y": pt.get("y"), "unit": unit} for pt in points],
            "clearance": to_mm(params.get("clearance")),
            "minWidth": to_mm(params.get("minWidth")),
            "padConnection": params.get("padConnection"),
        }
    )


def _position_file_to_export_pos(params: Dict[str, Any]) -> Dict[str, Any]:
    """export_position_file -> export_pos; kicad-cli writes mm or inches only."""
    units = params.get("units")
    if units == "mil":
        raise ValueError("units 'mil' is not supported by kicad-cli; use 'mm' or 'inch'")
    side = {"top": "front", "bottom": "back", "both": "both"}
    return {
        "outputPath": params.get("outputPath"),
        "format": (params.get("format") or "CSV").lower(),
        "units": "in" if units == "inch" else "mm",
        "side": side.get(params.get("side") or "both", "both"),
    }


def _vrml_to_export_3d_cli(params: Dict[str, Any]) -> Dict[str, Any]:
    """export_vrml -> export_3d_cli with format 'vrml'."""
    if params.get("includeComponents") is False:
        raise ValueError(
            "includeComponents=false is not supported by kicad-cli's VRML export; "
            "use export_3d_cli (step/glb/stl) with noComponents instead"
        )
    relative = bool(params.get("useRelativePaths"))
    return _drop_undefined(
        {
            "format": "vrml",
            "outputPath": params.get("outputPath"),
            "force": True,
            "modelsDir": "shapes3D" if relative else None,
            "modelsRelative": True if relative else None,
        }
    )


def _replace_component_to_edit_component(params: Dict[str, Any]) -> Dict[str, Any]:
    """replace_component -> edit_component (footprint + value)."""

    def present(value: Any) -> Any:
        return value if isinstance(value, str) and value.strip() else None

    footprint = present(params.get("newFootprint"))
    if footprint is None:
        component_id = params.get("newComponentId") or ""
        parts = component_id.split(":")
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            raise ValueError(
                "newComponentId must be a footprint in Library:Footprint form "
                '(e.g. "Resistor_SMD:R_0603_1608Metric"), got '
                f'"{component_id}"; or pass newFootprint'
            )
        footprint = component_id
    return _drop_undefined(
        {
            "reference": params.get("reference"),
            "footprint": footprint,
            "value": present(params.get("newValue")),
        }
    )


def _add_schematic_component_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """Shape add_schematic_component's arguments the way the engine reads them.

    The tool's schema takes ``symbol`` as "Library:Symbol" and a nested
    ``position``; the engine reads ``params["component"]`` with separate
    ``library`` / ``type`` and flat ``x`` / ``y``. This is the translation the
    retired TypeScript layer performed (schematic.ts, "Python expects flat x, y
    not nested position").
    """
    symbol = str(params.get("symbol") or "")
    library, separator, symbol_name = symbol.partition(":")
    if not separator or not library.strip() or not symbol_name.strip():
        raise ValueError(f'symbol must be "Library:Symbol" (e.g. Device:R), got "{symbol}"')
    position = params.get("position") or {}
    component = _drop_undefined(
        {
            "library": library,
            "type": symbol_name,
            "reference": params.get("reference"),
            "value": params.get("value"),
            "footprint": params.get("footprint") or "",
            "x": position.get("x", 0),
            "y": position.get("y", 0),
            "unit": params.get("unit") or 1,
            "angle": params.get("angle") or 0,
            "mirrorY": bool(params.get("mirrorY")),
            "excludeFromBoard": params.get("excludeFromBoard"),
        }
    )
    return {"schematicPath": params.get("schematicPath"), "component": component}


# tool name -> (engine command, params translator)
ALIASES: Dict[str, Tuple[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = {
    "add_zone": ("add_copper_pour", _add_zone_to_copper_pour),
    "export_position_file": ("export_pos", _position_file_to_export_pos),
    "export_vrml": ("export_3d_cli", _vrml_to_export_3d_cli),
    "replace_component": ("edit_component", _replace_component_to_edit_component),
}

# tools that keep their name but need their arguments reshaped
PARAM_TRANSFORMS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "add_schematic_component": _add_schematic_component_params,
}


# --------------------------------------------------------------------------- #
# the engine
# --------------------------------------------------------------------------- #


class Engine:
    """Owns the single KiCADInterface and serialises calls into it."""

    def __init__(self) -> None:
        self._interface: Optional[KiCADInterface] = None
        self._lock = threading.Lock()

    def _get(self) -> KiCADInterface:
        if self._interface is None:
            self._interface = KiCADInterface()
        return self._interface

    def call(self, command: str, params: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            return self._get().handle_command(command, params)


# --------------------------------------------------------------------------- #
# discovery tools implemented in Python
# --------------------------------------------------------------------------- #


def _tool_category_index(categories: Dict[str, Any]) -> Dict[str, str]:
    index: Dict[str, str] = {}
    for category in categories["categories"]:
        for name in category["tools"]:
            index.setdefault(name, category["name"])
    return index


def _search_tools(
    tools: Dict[str, Dict[str, Any]],
    category_index: Dict[str, str],
    params: Dict[str, Any],
) -> Dict[str, Any]:
    query = str(params.get("query") or "").strip().lower()
    wanted_category = params.get("category")
    limit = params.get("limit")
    try:
        limit_value = int(limit) if limit else 25
    except (TypeError, ValueError):
        limit_value = 25

    scored: List[Tuple[int, str]] = []
    for name, tool in tools.items():
        if name in TOOLBOX_CONTROLS or name in CATEGORY_BROWSERS:
            continue
        category = category_index.get(name)
        if wanted_category and _normalise(str(wanted_category)) != _normalise(str(category or "")):
            continue
        haystack = f"{name} {tool.get('description', '')}".lower()
        if query and query not in haystack:
            continue
        score = 0
        if query:
            if name.lower() == query:
                score = 4
            elif query in name.lower():
                score = 3
            elif any(word in name.lower() for word in query.split()):
                score = 2
            else:
                score = 1
        scored.append((score, name))

    scored.sort(key=lambda item: (-item[0], item[1]))
    matches = [
        {
            "name": name,
            "category": category_index.get(name),
            "description": tools[name].get("description", ""),
        }
        for _, name in scored[:limit_value]
    ]
    return {"success": True, "query": params.get("query", ""), "count": len(matches), "tools": matches}


def _list_tool_categories(categories: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "success": True,
        "categories": [
            {
                "name": category["name"],
                "description": category["description"],
                "tool_count": len(category["tools"]),
            }
            for category in categories["categories"]
        ],
    }


def _get_category_tools(categories: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    wanted = _normalise(str(params.get("category") or ""))
    for category in categories["categories"]:
        if _normalise(category["name"]) == wanted:
            return {
                "success": True,
                "category": category["name"],
                "description": category["description"],
                "tools": list(category["tools"]),
            }
    return {
        "success": False,
        "message": f"Unknown category: {params.get('category')}",
        "available": [category["name"] for category in categories["categories"]],
    }


# --------------------------------------------------------------------------- #
# server
# --------------------------------------------------------------------------- #


class KiCadMcpServer:
    def __init__(self) -> None:
        self.tools = _load_tool_definitions()
        self.categories = _load_categories()
        self.category_index = _tool_category_index(self.categories)
        self.toolboxes = ToolboxManager(self.tools, self.categories)
        self.prompts = prompts_module.load_prompts()
        self.engine = Engine()
        self.server: Server = Server(
            SERVER_NAME,
            version=_server_version(),
            description="MCP server for KiCAD PCB design operations",
        )
        # The runner validates incoming params against the *params* model, not
        # the request envelope (see Server._spec_requests).
        self.server.add_request_handler("tools/list", types.PaginatedRequestParams, self._list_tools)
        self.server.add_request_handler("tools/call", types.CallToolRequestParams, self._call_tool)
        self.server.add_request_handler(
            "resources/list", types.PaginatedRequestParams, self._list_resources
        )
        self.server.add_request_handler(
            "resources/templates/list", types.PaginatedRequestParams, self._list_resource_templates
        )
        self.server.add_request_handler(
            "resources/read", types.ReadResourceRequestParams, self._read_resource
        )
        self.server.add_request_handler(
            "prompts/list", types.PaginatedRequestParams, self._list_prompts
        )
        self.server.add_request_handler(
            "prompts/get", types.GetPromptRequestParams, self._get_prompt
        )

    # -- MCP handlers ------------------------------------------------------ #

    async def _list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        tools: List[types.Tool] = []
        for name in self.toolboxes.visible_names():
            definition = self.tools[name]
            tools.append(
                types.Tool(
                    name=name,
                    title=definition.get("title"),
                    description=definition.get("description") or "",
                    input_schema=_open_free_form_maps(
                        definition.get("inputSchema") or {"type": "object"}
                    ),
                )
            )
        return types.ListToolsResult(tools=tools)

    # -- resources --------------------------------------------------------- #

    async def _list_resources(self, ctx: Any, params: Any) -> types.ListResourcesResult:
        return types.ListResourcesResult(
            resources=[
                types.Resource(
                    uri=entry["uri"],
                    name=entry["name"],
                    mime_type=entry.get("mimeType"),
                )
                for entry in resources_module.list_resources()
            ]
        )

    async def _list_resource_templates(self, ctx: Any, params: Any) -> types.ListResourceTemplatesResult:
        # The TypeScript layer registered parameterised resources; their
        # concrete URIs are advertised through resources/list, which is what
        # this port does too, so there are no templates to declare separately.
        return types.ListResourceTemplatesResult(resource_templates=[])

    async def _read_resource(self, ctx: Any, params: Any) -> types.ReadResourceResult:
        uri = str(params.uri)
        contents = await anyio.to_thread.run_sync(
            resources_module.read_resource, uri, self.engine.call
        )
        if "blob" in contents:
            return types.ReadResourceResult(
                contents=[
                    types.BlobResourceContents(
                        uri=uri,
                        mime_type=contents.get("mimeType"),
                        blob=resources_module.decode_blob(contents["blob"]),
                    )
                ]
            )
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mime_type=contents.get("mimeType"),
                    text=contents.get("text") or "",
                )
            ]
        )

    # -- prompts ----------------------------------------------------------- #

    async def _list_prompts(self, ctx: Any, params: Any) -> types.ListPromptsResult:
        return types.ListPromptsResult(
            prompts=[
                types.Prompt(
                    name=entry["name"],
                    description=entry.get("description"),
                    arguments=[
                        types.PromptArgument(
                            name=argument["name"],
                            description=argument.get("description"),
                            required=bool(argument.get("required")),
                        )
                        for argument in entry.get("arguments") or []
                    ]
                    or None,
                )
                for entry in prompts_module.list_prompts(self.prompts)
            ]
        )

    async def _get_prompt(self, ctx: Any, params: Any) -> types.GetPromptResult:
        rendered = prompts_module.get_prompt(
            self.prompts, params.name, dict(params.arguments or {})
        )
        if rendered is None:
            raise ValueError(f"Unknown prompt: {params.name}")
        return types.GetPromptResult(
            description=rendered.get("description"),
            messages=[
                types.PromptMessage(
                    role=message["role"],
                    content=types.TextContent(**message["content"]),
                )
                for message in rendered["messages"]
            ],
        )

    # -- tools ------------------------------------------------------------- #

    async def _call_tool(self, ctx: Any, params: Any) -> types.CallToolResult:
        name = params.name
        arguments = dict(params.arguments or {})

        if not self.toolboxes.allowed(name):
            return self._result(
                {
                    "success": False,
                    "message": (
                        f"Tool {name} is not allowed in "
                        f"KICAD_MCP_OPERATING_MODE={self.toolboxes.operating_mode}."
                    ),
                },
                True,
            )

        if name in self.toolboxes.visible_names() or name in TOOLBOX_CONTROLS:
            try:
                result = await self._dispatch(name, arguments, ctx)
            except Exception as exc:  # noqa: BLE001 - surfaced to the client
                logger.error("Tool %s failed: %s", name, exc)
                return self._result({"success": False, "message": f"{type(exc).__name__}: {exc}"}, True)
            failed = isinstance(result, dict) and result.get("success") is False
            return self._result(result, failed)

        return self._result(
            {
                "success": False,
                "message": (
                    f"Tool {name} is not available. It is either unknown or its toolbox is "
                    "closed; call list_toolboxes and open_toolbox to enable it."
                ),
            },
            True,
        )

    # -- dispatch ---------------------------------------------------------- #

    async def _dispatch(self, name: str, arguments: Dict[str, Any], ctx: Any) -> Any:
        if name == "search_tools":
            return _search_tools(self.tools, self.category_index, arguments)
        if name == "list_tool_categories":
            return _list_tool_categories(self.categories)
        if name == "get_category_tools":
            return _get_category_tools(self.categories, arguments)
        if name == "list_toolboxes":
            return self._list_toolboxes()
        if name == "open_toolbox":
            return await self._change_toolboxes(arguments, opening=True, ctx=ctx)
        if name == "close_toolbox":
            return await self._change_toolboxes(arguments, opening=False, ctx=ctx)
        if name in parts_registry.TOOL_NAMES:
            return await anyio.to_thread.run_sync(parts_registry.call, name, arguments)

        command = name
        engine_params = arguments
        if name in ALIASES:
            command, translate = ALIASES[name]
            engine_params = translate(arguments)
        elif name in PARAM_TRANSFORMS:
            engine_params = PARAM_TRANSFORMS[name](arguments)
        return await anyio.to_thread.run_sync(self.engine.call, command, engine_params)

    # -- toolbox tools ----------------------------------------------------- #

    def _list_toolboxes(self) -> Dict[str, Any]:
        return {
            "success": True,
            "operating_mode": "write",
            "open_toolboxes": self.toolboxes.open_toolboxes(),
            "toolboxes": self.toolboxes.toolbox_report(),
        }

    async def _change_toolboxes(self, arguments: Dict[str, Any], opening: bool, ctx: Any) -> Dict[str, Any]:
        raw = arguments.get("toolboxes") or arguments.get("toolbox") or []
        names = [raw] if isinstance(raw, str) else list(raw)
        changed, unchanged, unknown = self.toolboxes.change(names, opening)
        if changed and ctx is not None:
            session = getattr(ctx, "session", None)
            if session is not None:
                try:
                    await session.send_tool_list_changed()
                except Exception as exc:  # noqa: BLE001 - notification is best-effort
                    logger.warning("Could not send tools/list_changed: %s", exc)
        action = "Opened" if opening else "Closed"
        return {
            "success": True,
            "message": f"{action} {len(changed)} toolbox(es)",
            "changed": changed,
            "unchanged": unchanged,
            "unknown": unknown,
            "open_toolboxes": self.toolboxes.open_toolboxes(),
        }

    # -- rendering --------------------------------------------------------- #

    @staticmethod
    def _result(result: Any, is_error: bool) -> types.CallToolResult:
        if isinstance(result, str):
            text = result
        else:
            try:
                text = json.dumps(result, indent=2, ensure_ascii=False, default=str)
            except Exception:  # noqa: BLE001 - last resort
                text = str(result)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            is_error=is_error,
        )

    # -- run --------------------------------------------------------------- #

    async def run(self) -> None:
        async with stdio_server() as (read_stream, write_stream):
            await self.server.run(
                read_stream,
                write_stream,
                # Advertise the same list_changed capabilities the TypeScript
                # server did: tools (open/close_toolbox), resources and prompts.
                self.server.create_initialization_options(
                    NotificationOptions(
                        prompts_changed=True,
                        resources_changed=True,
                        tools_changed=True,
                    )
                ),
            )


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=os.environ.get("KICAD_MCP_LOG_LEVEL", "INFO"))
    server = KiCadMcpServer()
    if server.toolboxes.toolbox_mode:
        logger.info(
            "Toolbox mode: %d tools visible, open: %s",
            len(server.toolboxes.visible_names()),
            ", ".join(server.toolboxes.open_toolboxes()) or "none",
        )
    else:
        logger.info("Serving all %d tools", len(server.tools))
    logger.info(
        "Operating mode: %s | %d resources | %d prompts",
        server.toolboxes.operating_mode,
        len(resources_module.list_resources()),
        len(server.prompts),
    )
    if server.toolboxes.unknown:
        logger.warning("Unknown toolbox name(s): %s", ", ".join(server.toolboxes.unknown))
    if server.toolboxes.unrecognised_mode:
        logger.warning(
            "Unrecognised %s value %r; falling back to readonly",
            operating_mode.OPERATING_MODE_ENV,
            server.toolboxes.unrecognised_mode,
        )
    anyio.run(server.run)


if __name__ == "__main__":
    main()
