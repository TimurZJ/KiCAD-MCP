"""Unit tests for the schematic structural audit and the batch-command guards built on it.

Covers commands/schematic_audit.py (pin index, power-unit detection, unplaced-unit
hint, paper bounds, audit_schematic) and the schematic_batch.py behaviours that
depend on it: the no-connect pin-type guard, the output/output direction guard,
auto power-unit instantiation, the unplaced-unit hint, and multi-unit-safe editing.

No real KiCAD install is needed: a small synthetic .kicad_sch with an embedded
multi-unit 74HC04 symbol is the fixture.
"""

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import schematic_batch as sb  # noqa: E402
from commands.schematic_audit import (  # noqa: E402
    audit_schematic,
    missing_power_units,
    paper_bounds,
    parse_pin_index,
    pin_type,
    pin_unit,
    placed_units_by_ref,
    ref_lib_ids,
    unplaced_unit_hint,
)
from commands.schematic_batch import (  # noqa: E402
    SchematicBatchCommands,
    _blocks_of_reference,
    _rewrite_blocks,
    _scan_placed_units,
)

# A 74HC04-like part: units 1-3 are inverters (input + output) and unit 7 is the
# dedicated power unit (GND/VCC). Only units 1 and 2 are placed on the sheet, so
# unit 3's output (pin 6) and unit 7's power pins (7, 14) are unreachable.
SCH = """(kicad_sch
  (version 20260101) (generator "eeschema")
  (paper "A2")
  (lib_symbols
    (symbol "74xx:74HC04"
      (symbol "74HC04_1_1"
        (pin input line (at -7.62 2.54 0) (length 2.54) (name "A1") (number "1"))
        (pin output line (at 7.62 2.54 180) (length 2.54) (name "Y1") (number "2"))
      )
      (symbol "74HC04_2_1"
        (pin input line (at -7.62 2.54 0) (length 2.54) (name "A2") (number "3"))
        (pin output line (at 7.62 2.54 180) (length 2.54) (name "Y2") (number "4"))
      )
      (symbol "74HC04_3_1"
        (pin input line (at -7.62 2.54 0) (length 2.54) (name "A3") (number "5"))
        (pin output line (at 7.62 2.54 180) (length 2.54) (name "Y3") (number "6"))
      )
      (symbol "74HC04_7_1"
        (pin power_in line (at 0 -7.62 90) (length 2.54) (name "GND") (number "7"))
        (pin power_in line (at 0 7.62 270) (length 2.54) (name "VCC") (number "14"))
      )
    )
  )
  (symbol (lib_id "74xx:74HC04") (at 101.6 101.6 0) (unit 1)
    (property "Reference" "U4" (at 101.6 96.52 0))
    (property "Value" "74HC04" (at 101.6 106.68 0))
    (property "Footprint" "" (at 101.6 101.6 0))
    (instances
      (project "p" (path "/abc" (reference "U4") (unit 1)))
    )
  )
  (symbol (lib_id "74xx:74HC04") (at 127 101.6 0) (unit 2)
    (property "Reference" "U4" (at 127 96.52 0))
    (property "Value" "74HC04" (at 127 106.68 0))
    (property "Footprint" "" (at 127 101.6 0))
    (instances
      (project "p" (path "/abc" (reference "U4") (unit 2)))
    )
  )
)
"""


def _write_sch(tmp_path: Path) -> Path:
    f = tmp_path / "m.kicad_sch"
    f.write_text(SCH, encoding="utf-8")
    return f


class TestPinIndex:
    def test_parse_pin_index(self):
        idx = parse_pin_index(SCH)
        assert idx["pins"][("74xx:74HC04", "1")]["type"] == "input"
        assert idx["pins"][("74xx:74HC04", "2")]["type"] == "output"
        assert idx["pins"][("74xx:74HC04", "7")]["type"] == "power_in"
        assert idx["pins"][("74xx:74HC04", "7")]["unit"] == 7
        assert idx["units"]["74xx:74HC04"] == {1, 2, 3, 7}
        assert idx["power_unit"]["74xx:74HC04"] == 7

    def test_ref_lib_ids_and_units(self):
        assert ref_lib_ids(SCH) == {"U4": "74xx:74HC04"}
        assert placed_units_by_ref(SCH) == {"U4": {1, 2}}

    def test_pin_type_and_unit(self):
        idx = parse_pin_index(SCH)
        libs = ref_lib_ids(SCH)
        assert pin_type(idx, libs, "U4", "1") == "input"
        assert pin_type(idx, libs, "U4", "6") == "output"
        assert pin_type(idx, libs, "U4", "99") is None
        assert pin_unit(idx, libs, "U4", "6") == 3
        assert pin_unit(idx, libs, "NOPE", "1") is None

    def test_missing_power_units(self):
        assert missing_power_units(SCH) == [
            {"reference": "U4", "lib_id": "74xx:74HC04", "power_unit": 7}
        ]

    def test_missing_power_units_none_when_placed(self):
        placed_power = SCH.replace("(at 127 101.6 0) (unit 2)", "(at 127 101.6 0) (unit 7)")
        assert missing_power_units(placed_power) == []

    def test_unplaced_unit_hint(self):
        idx = parse_pin_index(SCH)
        libs = ref_lib_ids(SCH)
        placed = placed_units_by_ref(SCH)
        # pin 6 lives on unit 3, which is not placed
        hint = unplaced_unit_hint(idx, libs, "U4", "6", placed)
        assert hint is not None and "unit 3" in hint
        # pin 1 lives on unit 1, which is placed -> no hint
        assert unplaced_unit_hint(idx, libs, "U4", "1", placed) is None
        # unknown pin -> no hint
        assert unplaced_unit_hint(idx, libs, "U4", "99", placed) is None

    def test_paper_bounds(self):
        assert paper_bounds(SCH) == (594.0, 420.0)  # A2 landscape


class TestAuditSchematic:
    def test_audit_reports_missing_power_units_and_grid(self, tmp_path):
        f = _write_sch(tmp_path)
        a = audit_schematic(str(f), check_bounds=True, check_grid=True)
        assert a["success"] is True
        assert a["missing_power_units_count"] == 1
        assert a["missing_power_units"][0]["reference"] == "U4"
        # both placed units sit on the 1.27mm grid
        assert a["off_grid_count"] == 0
        assert a["out_of_bounds_count"] == 0
        assert a["collision_count"] == 0

    def test_audit_flags_off_grid_and_out_of_bounds(self, tmp_path):
        text = (
            '(kicad_sch (paper "A2")\n'
            '(symbol (lib_id "Device:R") (at 120.6 101.6 0) (unit 1)\n'
            '  (property "Reference" "R1" (at 120.6 100 0)))\n'
            '(symbol (lib_id "Device:R") (at 700 101.6 0) (unit 1)\n'
            '  (property "Reference" "R2" (at 700 100 0)))\n'
            ")\n"
        )
        f = tmp_path / "bad.kicad_sch"
        f.write_text(text, encoding="utf-8")
        a = audit_schematic(str(f))
        assert a["off_grid_count"] >= 1
        assert a["out_of_bounds_count"] >= 1

    def test_audit_missing_file(self):
        a = audit_schematic("/nope/does-not-exist.kicad_sch")
        assert a["success"] is False


class TestScanHelpers:
    def test_scan_placed_units(self):
        units, pos = _scan_placed_units(SCH)
        assert units == {"U4": {1, 2}}
        assert pos["U4"] == (101.6, 101.6)

    def test_blocks_of_reference(self):
        blocks = list(_blocks_of_reference(SCH, "U4"))
        assert len(blocks) == 2
        # each block is (start, end, text) and the text carries the reference
        for _s, _e, blk in blocks:
            assert '"U4"' in blk

    def test_rewrite_blocks(self):
        blocks = list(_blocks_of_reference(SCH, "U4"))
        edits = [(s, e, blk.replace('"U4"', '"U40"')) for s, e, blk in blocks]
        out = _rewrite_blocks(SCH, edits)
        assert out.count('"U40"') >= 2
        assert '"U4"' not in out.replace('"U40"', "")


class TestNoConnectGuard:
    def _cmd(self, monkeypatch, f):
        fake_loc = types.SimpleNamespace(
            get_pin_location=lambda p, ref, pin: [10.0, 20.0] if pin == "2" else None,
            get_all_symbol_pins=lambda p, ref: {"1": [0, 0], "2": [1, 0], "5": [2, 0], "6": [3, 0]},
        )
        monkeypatch.setattr(sb, "PinLocator", lambda: fake_loc)
        monkeypatch.setattr(
            sb, "WireManager", types.SimpleNamespace(add_no_connect=lambda p, loc: True)
        )
        return SchematicBatchCommands(types.SimpleNamespace())

    def test_rejects_input_and_power_in(self, monkeypatch, tmp_path):
        f = _write_sch(tmp_path)
        c = self._cmd(monkeypatch, f)
        r = c.batch_add_no_connects(
            {
                "schematicPath": str(f),
                "pins": [
                    {"componentRef": "U4", "pinName": "1"},  # input -> reject
                    {"componentRef": "U4", "pinName": "7"},  # power_in -> reject
                    {"componentRef": "U4", "pinName": "2"},  # output -> allow
                ],
            }
        )
        rejected = {r_["pinName"] for r_ in r.get("rejected", [])}
        assert rejected == {"1", "7"}
        assert len(r["placed"]) == 1
        assert r["success"] is True

    def test_unplaced_unit_hint_in_failure(self, monkeypatch, tmp_path):
        f = _write_sch(tmp_path)
        c = self._cmd(monkeypatch, f)
        r = c.batch_add_no_connects(
            {
                "schematicPath": str(f),
                "pins": [{"componentRef": "U4", "pinName": "6"}],  # output on unit 3 (unplaced)
            }
        )
        assert len(r["failed"]) == 1
        assert "unit 3" in r["failed"][0]["reason"]


class TestDirectionGuard:
    def test_two_outputs_on_one_net(self, tmp_path):
        f = _write_sch(tmp_path)
        c = SchematicBatchCommands(types.SimpleNamespace())
        errors = c._net_direction_errors(str(f), {"U4": {"2": "N", "6": "N"}})
        assert len(errors) == 1 and "N" in errors[0]
        # one output alone is fine
        assert c._net_direction_errors(str(f), {"U4": {"2": "N"}}) == []


class TestPowerUnitAutoPlace:
    def test_instantiate_missing_power_unit(self, tmp_path):
        f = _write_sch(tmp_path)
        calls = []

        def handler(cmd, p):
            calls.append((cmd, p))
            return {"success": True}

        c = SchematicBatchCommands(types.SimpleNamespace(handle_command=handler))
        out = c._auto_instantiate_power_units(str(f), ["U4"])
        assert len(out) == 1 and out[0]["unit"] == 7
        assert calls[0][0] == "add_schematic_component"
        assert calls[0][1]["unit"] == 7 and calls[0][1]["reference"] == "U4"

    def test_auto_place_power_flags(self, tmp_path):
        f = _write_sch(tmp_path)
        calls = []

        def handler(cmd, p):
            calls.append((cmd, p))
            return {"success": True}

        c = SchematicBatchCommands(types.SimpleNamespace(handle_command=handler))
        loc = types.SimpleNamespace(get_pin_location=lambda p, ref, pin: [1.0, 2.0])
        flags = c._auto_place_power_flags(str(f), {"U4": {"14": "+3V3", "7": "GND"}}, loc)
        assert {fl["net"] for fl in flags} == {"+3V3", "GND"}
        assert all(c_[0] == "add_schematic_component" for c_ in calls)

    def test_no_place_when_power_unit_present(self, tmp_path):
        text = SCH.replace("(at 127 101.6 0) (unit 2)", "(at 127 101.6 0) (unit 7)")
        f = tmp_path / "has_pwr.kicad_sch"
        f.write_text(text, encoding="utf-8")
        calls = []
        c = SchematicBatchCommands(
            types.SimpleNamespace(handle_command=lambda cmd, p: calls.append(p) or {"success": True})
        )
        assert c._auto_instantiate_power_units(str(f), ["U4"]) == []
        assert calls == []


class TestUnplacedHintInConnect:
    def test_connect_reports_missing_unit(self, monkeypatch, tmp_path):
        f = _write_sch(tmp_path)
        monkeypatch.setattr(
            sb,
            "PinLocator",
            lambda: types.SimpleNamespace(
                get_pin_location=lambda p, ref, pin: None,
                get_pin_angle=lambda p, ref, pin: 0,
                get_all_symbol_pins=lambda p, ref: {"1": [0, 0], "2": [1, 0], "5": [2, 0], "6": [3, 0]},
            ),
        )
        monkeypatch.setattr(
            sb, "WireManager", types.SimpleNamespace(add_labels_and_wires=lambda *a, **k: True)
        )

        from commands import schematic as sch_mod

        monkeypatch.setattr(
            sch_mod.SchematicManager, "load_schematic", staticmethod(lambda p: object())
        )

        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_connect(
            {"schematicPath": str(f), "connections": {"U4": {"6": "N1"}}}
        )
        assert len(r["failed"]) == 1
        assert "unit 3" in r["failed"][0]["reason"]


class TestMultiUnitEdit:
    def test_apply_fields_all_units(self, tmp_path):
        f = _write_sch(tmp_path)
        c = SchematicBatchCommands(types.SimpleNamespace())
        changed = c._apply_fields_all_units(f, "U4", "U40", "74HC04X", "FP_X")
        assert changed == 2
        text = f.read_text(encoding="utf-8")
        assert text.count('(property "Reference" "U40"') == 2
        assert text.count('(reference "U40")') == 2
        assert text.count('"74HC04X"') == 2
        assert text.count('"FP_X"') == 2

    def test_batch_edit_renames_every_unit(self, tmp_path):
        f = _write_sch(tmp_path)
        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_edit_schematic_components(
            {
                "schematicPath": str(f),
                "components": {"U4": {"newReference": "U40", "value": "74HC04X"}},
            }
        )
        assert r["success"] is True and r["updated_count"] == 1
        assert r["updated"]["U4"]["units"] == [1, 2]
        text = f.read_text(encoding="utf-8")
        assert text.count('(property "Reference" "U40"') == 2
        # audit fields are attached to the response
        assert "missing_power_units" in r

    def test_single_unit_delegates(self, monkeypatch, tmp_path):
        # A single-unit reference must fall through to the single editor.
        f = tmp_path / "one.kicad_sch"
        f.write_text('(kicad_sch (lib_symbols)\n(symbol (lib_id "Device:R") (at 1 1 0) (unit 1)'
                     ' (property "Reference" "R1" (at 1 0 0)) (property "Value" "10k" (at 1 2 0)))\n)')
        calls = []

        def fake_edit(params):
            calls.append(params)
            return {"success": True, "updated": {"value": params.get("value")}}

        c = SchematicBatchCommands(types.SimpleNamespace(_handle_edit_schematic_component=fake_edit))
        r = c.batch_edit_schematic_components(
            {"schematicPath": str(f), "components": {"R1": {"value": "22k"}}}
        )
        assert r["success"] is True
        assert calls and calls[0]["reference"] == "R1" and calls[0]["value"] == "22k"
