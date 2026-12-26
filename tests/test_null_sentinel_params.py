"""A JSON ``null`` that an MCP client stringifies to ``"null"`` means "no filter".

An optional string parameter left as the literal ``"null"`` made
``get_component_list`` return an empty list (layer filter matched nothing) and
``get_pads`` report ``Component not found: null``. ``handle_command`` now
normalizes those sentinels to ``None`` at the single dispatch funnel.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit


def test_null_and_undefined_strings_become_none():
    from kicad_interface import _clean_null_sentinels

    assert _clean_null_sentinels("null") is None
    assert _clean_null_sentinels("NULL") is None
    assert _clean_null_sentinels(" undefined ") is None
    # Real values are preserved, including literals some schemas enumerate.
    assert _clean_null_sentinels("none") == "none"
    assert _clean_null_sentinels("") == ""
    assert _clean_null_sentinels("F.Cu") == "F.Cu"
    assert _clean_null_sentinels(0) == 0
    assert _clean_null_sentinels(False) is False


def test_nested_params_are_cleaned():
    from kicad_interface import _clean_null_sentinels

    cleaned = _clean_null_sentinels(
        {
            "reference": "null",
            "params": {"layer": "null", "unit": "mm"},
            "refs": ["null", "R1"],
        }
    )
    assert cleaned == {
        "reference": None,
        "params": {"layer": None, "unit": "mm"},
        "refs": [None, "R1"],
    }


def test_handle_command_cleans_params_before_dispatch(monkeypatch):
    """handle_command hands the handler a None, not the string "null"."""
    import kicad_interface
    from kicad_interface import KiCADInterface

    seen = {}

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

    def handler(params):
        seen.update(params)
        return {"success": True}

    iface.command_routes = {"get_pads": handler}

    result = iface.handle_command("get_pads", {"reference": "null"})

    assert result["success"] is True
    assert seen == {"reference": None}
