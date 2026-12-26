"""Comprehensive, self-describing feedback for tool calls.

A failed reply must tell the caller *what* went wrong, *why*, and *how to fix it*
without a round-trip to the user. These tests cover the structured ``error``
block, the ``hint``, the stringified-null ``inputWarnings``, and the
``moves``/``placements`` precedence that produced the "Missing moves" error.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit


def test_classify_known_failures():
    from utils.feedback import classify

    assert classify("batch_move_components", "Missing moves", "") == "missing_moves"
    assert classify("save_board", "Failed", "must have a kicad_pcb extension") == "bad_extension"
    assert classify("get_pads", "No board is loaded", "") == "board_not_open"
    assert classify("get_pads", "Component not found", "Could not find: null") == "component_not_found"
    assert classify("whatever", "totally unrecognised", "") is None


def test_classify_symbol_lookup_misses():
    from utils.feedback import classify

    # A library-symbol miss on the symbol-pin tools must not be reported as a
    # board reference-designator error.
    assert classify("list_symbol_pins", "Symbol '1liba:Nope' not found", "") == "symbol_not_found"
    assert (
        classify("batch_list_symbol_pins", "Library 'Nope' not found", "") == "library_not_found"
    )
    # The same text on a board command keeps the board-centric code.
    assert classify("get_pads", "Symbol 'X' not found", "") == "component_not_found"


def test_enrich_failure_adds_error_block_and_hint():
    from utils.feedback import enrich_failure

    result = {"success": False, "message": "Missing moves", "errorDetails": "Provide moves"}
    enriched = enrich_failure(
        result,
        "batch_move_components",
        {"moves": {}, "placements": [{"reference": "R1", "x": 1, "y": 2}]},
    )

    assert enriched is result
    err = enriched["error"]
    assert err["code"] == "missing_moves"
    assert err["command"] == "batch_move_components"
    assert err["summary"] and err["detail"]
    assert "placements" in err["fix"]
    assert enriched["hint"] == err["fix"]
    # The compact "received" view keeps the empty moves and the placements count.
    assert err["received"]["moves"] == {"_type": "object", "_keys": []}
    assert err["received"]["placements"] == {"_type": "array", "_count": 1}


def test_enrich_failure_leaves_success_and_existing_error_alone():
    from utils.feedback import enrich_failure

    ok = {"success": True}
    assert enrich_failure(ok, "x", {}) == ok
    already = {"success": False, "message": "m", "error": {"code": "x"}}
    assert enrich_failure(already, "x", {})["error"] == {"code": "x"}


def test_sentinel_warnings_name_each_parameter():
    from utils.feedback import sentinel_warnings

    warnings = sentinel_warnings(["layer", "boundingBox.unit"])
    assert len(warnings) == 2
    assert "layer" in warnings[0] and "null" in warnings[0]
    assert "boundingBox.unit" in warnings[1]


def _iface(command_routes):
    from kicad_interface import KiCADInterface

    iface = KiCADInterface.__new__(KiCADInterface)
    iface.use_ipc = False
    iface.ipc_backend = None
    iface.ipc_board_api = None
    iface.board = None
    iface.session_backend = None
    iface._refuse_if_schematic_open = lambda command, params: None
    iface._kicad_session = lambda force=False: {}
    iface._live_board_access = lambda command, params: None
    iface._load_board_named_by_params = lambda command, params: None
    iface.command_routes = command_routes
    return iface


def test_handle_command_enriches_a_failure():
    iface = _iface({"get_pads": lambda params: {"success": False, "message": "No board is loaded", "errorDetails": "Load or create a board first"}})
    result = iface.handle_command("get_pads", {"reference": "null"})

    assert result["error"]["code"] == "board_not_open"
    assert result["hint"]
    # reference="null" was normalized; the caller is told about it.
    assert any("reference" in w for w in result["inputWarnings"])


def test_empty_moves_falls_through_to_placements():
    from kicad_interface import KiCADInterface

    items = KiCADInterface._normalize_batch_moves(
        {"moves": {}, "placements": [{"reference": "R1", "x": 1, "y": 2}]}
    )
    assert items == [("R1", {"reference": "R1", "x": 1, "y": 2})]
    # Empty on both sides is genuinely nothing to do.
    assert KiCADInterface._normalize_batch_moves({"moves": {}, "placements": []}) == []
