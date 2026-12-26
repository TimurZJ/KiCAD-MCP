#!/usr/bin/env python3
"""Standalone MCP server for schematic checks: geometric collisions + native ERC.

Two tools, complementary:

  * ``sch_detect_collisions`` -- collisions among symbols, pins, net labels and
    wires/buses only. Reference / Value / Footprint and free schematic text are
    never considered, so a tidy but text-crowded sheet never trips it.
  * ``sch_run_erc`` -- ``kicad-cli sch erc --format json`` wrapped into
    structured violations. ERC is the authoritative connectivity check
    (``multiple_net_names`` shorts, ``pin_not_connected``, ``power_pin_not_driven``
    …); a bounding-box scan cannot replace it.

The geometry/CLI engines live in ``commands/collision_detect.py`` so this file
and the main KiCAD MCP server share one implementation.

Run:  ``python kicad_collision_mcp.py``   (stdio transport)

Add to an MCP client, e.g. VS Code ``.vscode/mcp.json``::

    {
      "servers": {
        "kicad-sch-check": {
          "command": "python",
          "args": ["/home/timur/VSCodeProj/KicadMCP/python/kicad_collision_mcp.py"]
        }
      }
    }
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

# mcp 2.x renamed FastMCP -> MCPServer; support both so the file runs either way.
try:  # pragma: no cover - import shim
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore

from commands.collision_detect import (  # noqa: E402
    detect_schematic_collisions,
    run_schematic_erc,
)

mcp = _Server("kicad-sch-check")


@mcp.tool()
def sch_detect_collisions(
    sch_path: str,
    padding_mm: float = 0.05,
    check_wires: bool = True,
    ignore_power_flags: bool = True,
) -> Dict[str, Any]:
    """Detect collisions among symbols, pins, net labels and wires/buses.

    Text (Reference / Value / Footprint / free text) is never reported.

    Args:
        sch_path: Absolute path to the .kicad_sch file.
        padding_mm: Extra clearance margin (mm) between bodies/labels.
        check_wires: Also flag wire/bus segments crossing unrelated symbol bodies.
        ignore_power_flags: Skip #PWR / #FLG power and flag symbols.
    """
    return detect_schematic_collisions(
        {
            "schematicPath": sch_path,
            "padding_mm": padding_mm,
            "check_wires": check_wires,
            "ignore_power_flags": ignore_power_flags,
        }
    )


@mcp.tool()
def sch_run_erc(sch_path: str, severity: str = "all") -> Dict[str, Any]:
    """Run ``kicad-cli sch erc --format json`` and return structured violations.

    Args:
        sch_path: Absolute path to the .kicad_sch file.
        severity: "all" (default), "error" or "warning".
    """
    return run_schematic_erc({"schematicPath": sch_path, "severity": severity})


if __name__ == "__main__":
    mcp.run(transport="stdio")
