"""list_schematic_components: filtering, field selection, sorting, counting.

Covers the parameters added for "give me only the U/C/L parts, and only the
attributes I tick": filter.referencePattern (glob), filter.value, select /
fields (the "virtual checkboxes"), sortBy / descending, limit, countOnly, and
the custom-property extractor.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

import commands.schematic_handlers as sh  # noqa: E402
from kicad_interface import KiCADInterface  # noqa: E402


class _Val:
    def __init__(self, v):
        self.value = v


class _Prop:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, _Val(v))


class _Sym:
    def __init__(self, ref, value, lib_id, footprint, at, uuid="u"):
        self.property = _Prop(Reference=ref, Value=value, Footprint=footprint)
        self.lib_id = _Val(lib_id)
        self.at = _Val(at)
        self.uuid = _Val(uuid)


class _Sch:
    def __init__(self, syms):
        self.symbol = syms


def _iface():
    return KiCADInterface.__new__(KiCADInterface)


@pytest.fixture
def sch_file(tmp_path):
    """A real file so Path.exists() and the property extractor both work."""
    p = tmp_path / "board.kicad_sch"
    p.write_text(
        "(kicad_sch\n"
        "  (lib_symbols\n"
        '    (symbol "Device:R" (property "Reference" "R" (at 0 0 0)))\n'
        "  )\n"
        '  (symbol (lib_id "Device:R") (at 10 10 0) (uuid "u1")\n'
        '    (property "Reference" "R1" (at 0 0 0))\n'
        '    (property "Value" "10k" (at 0 0 0))\n'
        '    (property "Footprint" "" (at 0 0 0))\n'
        '    (property "Datasheet" "~" (at 0 0 0))\n'
        '    (property "MPN" "RC0603FR" (at 0 0 0))\n'
        '    (property "Manufacturer" "Yageo" (at 0 0 0))\n'
        "  )\n"
        ")\n",
        encoding="utf-8",
    )
    return p


_SYMS = [
    _Sym("U1", "74HC595", "74xx:74HC595", "Package_SO:SOIC-16", [100, 50, 0]),
    _Sym("U2", "74HC165", "74xx:74HC165", "Package_SO:SOIC-16", [120, 50, 0]),
    _Sym("C1", "100nF", "Device:C", "Capacitor_SMD:C_0805", [10, 10, 0]),
    _Sym("C2", "10uF", "Device:C_Polarized", "Capacitor_SMD:CP_0805", [20, 10, 0]),
    _Sym("L1", "10uH", "Device:L", "Inductor_SMD:L_0805", [30, 10, 90]),
    _Sym("R1", "10k", "Device:R", "Resistor_SMD:R_0805", [40, 10, 0]),
]


@pytest.fixture
def patched(monkeypatch, sch_file):
    monkeypatch.setattr(sh.SchematicManager, "load_schematic", lambda p: _Sch(list(_SYMS)))
    return sch_file


def _call(patched, **params):
    return _iface()._handle_list_schematic_components(
        {"schematicPath": str(patched), **params}
    )


def test_returns_all_by_default(patched):
    r = _call(patched)
    assert r["success"] and r["count"] == 6 and r["total"] == 6
    assert {"reference", "libId", "value", "position", "properties"} <= set(r["components"][0])


def test_reference_pattern_glob(patched):
    r = _call(patched, filter={"referencePattern": "U*"})
    assert [c["reference"] for c in r["components"]] == ["U1", "U2"]

    r = _call(patched, filter={"referencePattern": "C?"})
    assert [c["reference"] for c in r["components"]] == ["C1", "C2"]


def test_reference_prefix(patched):
    r = _call(patched, filter={"referencePrefix": "C"})
    assert sorted(c["reference"] for c in r["components"]) == ["C1", "C2"]


def test_value_filter(patched):
    r = _call(patched, filter={"value": "10uH"})
    assert [c["reference"] for c in r["components"]] == ["L1"]

    # glob works too, and matching is case-insensitive
    r = _call(patched, filter={"value": "100N*"})
    assert [c["reference"] for c in r["components"]] == ["C1"]


def test_select_names_only(patched):
    r = _call(patched, select=["reference"])
    assert all(set(c.keys()) == {"reference"} for c in r["components"])
    assert r["count"] == 6


def test_select_names_and_coords(patched):
    r = _call(patched, select=["reference", "position"])
    u1 = next(c for c in r["components"] if c["reference"] == "U1")
    assert set(u1.keys()) == {"reference", "position"}
    assert u1["position"] == {"x": 100.0, "y": 50.0}


def test_fields_alias_for_select(patched):
    r = _call(patched, fields=["reference", "value"])
    assert set(r["components"][0].keys()) == {"reference", "value"}


def test_sort_by_reference_and_limit(patched):
    r = _call(patched, sortBy="reference", limit=3)
    assert [c["reference"] for c in r["components"]] == ["C1", "C2", "L1"]
    assert r["count"] == 3 and r["total"] == 6


def test_sort_descending(patched):
    r = _call(patched, sortBy="reference", descending=True)
    assert [c["reference"] for c in r["components"]][0] == "U2"


def test_count_only(patched):
    r = _call(patched, countOnly=True, filter={"referencePattern": "C*"})
    assert r == {"success": True, "count": 2, "total": 2}


def test_unknown_select_field_rejected(patched):
    r = _call(patched, select=["reference", "bogus"])
    assert r["success"] is False and "bogus" in r["message"]


def test_unknown_sort_rejected(patched):
    r = _call(patched, sortBy="bogus")
    assert r["success"] is False and "bogus" in r["message"]


def test_missing_schematic_path():
    r = _iface()._handle_list_schematic_components({})
    assert r["success"] is False and "schematicPath" in r["message"]


def test_custom_properties_extracted(sch_file):
    iface = _iface()
    props = iface._schematic_custom_properties(sch_file)
    assert props["R1"] == {"MPN": "RC0603FR", "Manufacturer": "Yageo"}
    # Built-in fields are never reported as custom properties.
    assert "Value" not in props["R1"] and "Footprint" not in props["R1"]
