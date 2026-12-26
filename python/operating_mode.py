"""Operating modes — Python port of the retired ``operating-mode.ts``.

    KICAD_MCP_OPERATING_MODE unset or "write"  every tool (the default)
    "readonly"       only tools that cannot change the design or project
    "manufacturing"  readonly plus the export tools that produce fabrication
                     and documentation output

Default-deny: a tool is allowed in readonly mode only if READ_ONLY_TOOLS names
it, so a new tool is hidden until someone reviews it. An unrecognised value
fails closed to readonly.
"""

from __future__ import annotations

import os
from typing import Optional, Set, Tuple

OPERATING_MODE_ENV = "KICAD_MCP_OPERATING_MODE"

WRITE = "write"
READONLY = "readonly"
MANUFACTURING = "manufacturing"

_ALIASES = {"write": WRITE, "readonly": READONLY, "manufacturing": MANUFACTURING}


def parse_operating_mode(raw: Optional[str]) -> Tuple[str, Optional[str]]:
    """Return (mode, unrecognised_raw_value). '-' , '_' , spaces and case ignored."""
    value = (raw or "").strip()
    if value == "":
        return WRITE, None
    key = value.lower().replace("-", "").replace("_", "").replace(" ", "")
    mode = _ALIASES.get(key)
    if mode:
        return mode, None
    return READONLY, value


def mode_from_env() -> Tuple[str, Optional[str]]:
    return parse_operating_mode(os.environ.get(OPERATING_MODE_ENV))


# Tools that never change the design, the project, libraries, library tables or
# KiCad's configuration, and never launch or drive the KiCad GUI. Loading a
# project into the session counts as reading. Some write output files outside
# the design (a DRC report, a rendered preview); that is allowed.
READ_ONLY_TOOLS: Set[str] = {
    # Discovery
    "search_tools",
    "list_tool_categories",
    "get_category_tools",
    "list_toolboxes",
    "open_toolbox",
    "close_toolbox",
    # Projects, libraries and parts lookups
    "batch_list_symbol_pins",
    "check_kicad_ui",
    "digikey_check_library_availability",
    "digikey_search_parts",
    "digikey_test_connection",
    "find_duplicate_symbols",
    "get_backend_state",
    "get_datasheet_url",
    "get_footprint_info",
    "get_jlcpcb_database_stats",
    "get_jlcpcb_part",
    "get_project_info",
    "get_registry_part",
    "get_symbol_info",
    "is_dirty",
    "list_footprint_libraries",
    "list_libraries",
    "list_library_footprints",
    "list_library_symbols",
    "list_library_table",
    "list_symbol_libraries",
    "list_symbol_pins",
    "list_symbols_in_library",
    "load_schematic",
    "open_board",
    "open_project",
    "reload_board",
    "search_footprints",
    "search_jlcpcb_parts",
    "search_parts_registry",
    "search_symbols",
    "suggest_jlcpcb_alternatives",
    # Board inspection
    "check_clearance",
    "audit_via_nets",
    "check_courtyard_overlaps",
    "check_freerouting",
    "check_placement_clearance",
    "estimate_airwire_lengths",
    "find_component",
    "get_board_2d_view",
    "get_board_extents",
    "get_board_info",
    "get_board_origin",
    "get_component_geometry",
    "get_component_list",
    "get_component_pads",
    "get_component_properties",
    "get_design_rules",
    "get_drc_violations",
    "get_layer_list",
    "get_stackup",
    "get_net_pads",
    "get_nets_list",
    "get_pad_position",
    "get_pads",
    "query_design",
    "check_design_parity",
    "run_design_audit",
    "get_ratsnest",
    "list_graphics",
    "query_traces",
    "summarize_vias",
    "summarize_net_copper",
    "query_zones",
    "run_drc",
    # Schematic inspection
    "find_orphaned_wires",
    "check_schematic_legibility",
    "find_overlapping_elements",
    "find_wires_crossing_symbols",
    "generate_netlist",
    "get_elements_in_region",
    "get_net_at_point",
    "get_net_connections",
    "get_component_variant",
    "get_schematic_component",
    "get_schematic_pin_locations",
    "get_schematic_view",
    "get_schematic_view_region",
    "get_sheet_properties",
    "get_wire_connections",
    "list_floating_labels",
    "list_variants",
    "list_schematic_components",
    "list_schematic_labels",
    "list_schematic_libraries",
    "list_schematic_nets",
    "list_schematic_rectangles",
    "list_schematic_texts",
    "list_schematic_wires",
    "run_erc",
    "validate_schematic",
    "validate_symbol_library",
}

# Export tools: produce output files from the design without changing it.
EXPORT_TOOLS: Set[str] = {
    "export_3d",
    "export_3d_cli",
    "export_bom",
    "export_drill",
    "export_gencad",
    "export_gerber",
    "export_gerber_single",
    "export_gerbers",
    "export_ipc2581",
    "export_ipcd356",
    "export_netlist",
    "export_odb",
    "export_pcb_dxf",
    "export_pcb_pdf",
    "export_pcb_svg",
    "export_pdf",
    "export_pos",
    "export_position_file",
    "export_sch_bom",
    "export_sch_dxf",
    "export_sch_hpgl",
    "export_sch_pdf",
    "export_sch_ps",
    "export_sch_python_bom",
    "export_sch_svg",
    "export_schematic_pdf",
    "export_schematic_svg",
    "export_svg",
    "export_variant_bom",
    "export_vrml",
}


def allowed_in_mode(tool: str, mode: str) -> bool:
    """Whether `mode` allows `tool`."""
    if mode == WRITE:
        return True
    if tool in READ_ONLY_TOOLS:
        return True
    return mode == MANUFACTURING and tool in EXPORT_TOOLS
