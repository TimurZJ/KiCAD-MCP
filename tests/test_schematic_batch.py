"""
Unit tests for batch schematic authoring commands (commands/schematic_batch.py).

Pure helpers are tested directly; handlers are tested for parameter validation and
orchestration with the heavy dependencies (DynamicSymbolLoader / PinLocator /
WireManager / interface handlers) stubbed, so no real KiCad install is needed.
"""

import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import schematic_batch as sb  # noqa: E402
from commands.schematic_batch import (  # noqa: E402
    SchematicBatchCommands,
    _bbox_from_pins,
    _field_positions_for_pins,
    _find_facing_label,
    _find_project_root,
    _snap,
)


class TestHelpers:
    def test_snap(self):
        # 1.27mm (50-mil) grid
        assert _snap(1.27) == 1.27
        assert _snap(2.54) == 2.54
        assert _snap(0.6) == 0.0  # rounds down to 0
        assert _snap(2.0) == 2.54  # nearest grid point

    def test_find_project_root(self, tmp_path):
        (tmp_path / "proj.kicad_pro").write_text("{}")
        sub = tmp_path / "a" / "b"
        sub.mkdir(parents=True)
        assert _find_project_root(sub) == tmp_path.resolve()

    def test_find_project_root_fallback(self, tmp_path):
        sub = tmp_path / "x"
        sub.mkdir()
        assert _find_project_root(sub) == sub  # no .kicad_pro anywhere -> start dir

    def test_find_facing_label(self, tmp_path):
        f = tmp_path / "s.kicad_sch"
        # A label "VBUS" at (10,20) angle 0; a pin at (24,20) facing it needs orientation 180.
        f.write_text('(kicad_sch (label "VBUS" (at 10 20 0)))')
        assert _find_facing_label(f, "VBUS", [12, 20], orientation=180) == [10.0, 20.0]
        # Wrong net -> None
        assert _find_facing_label(f, "GND", [12, 20], orientation=180) is None
        # Too far -> None
        assert _find_facing_label(f, "VBUS", [100, 200], orientation=180) is None

    def test_facing_label_must_be_on_the_pins_axis(self, tmp_path):
        # The HV PWR case: C39's pin at (351.79, 96.52) points left (180); a "U10 BST"
        # label at angle 0 sits 9 mm left and 10 mm down. Joining them drew a diagonal.
        f = tmp_path / "s.kicad_sch"
        f.write_text('(kicad_sch (label "U10 BST" (at 342.9 106.68 0)))')
        assert _find_facing_label(f, "U10 BST", [351.79, 96.52], orientation=180) is None
        # Same label straight out to the left of the pin, on its row: a wire is right.
        assert _find_facing_label(f, "U10 BST", [351.79, 106.68], orientation=180) == [
            342.9,
            106.68,
        ]

    def test_facing_label_behind_the_pin_is_not_facing(self, tmp_path):
        # A pin pointing left (180) with the label to its right would wire back
        # across its own symbol body.
        f = tmp_path / "s.kicad_sch"
        f.write_text('(kicad_sch (label "VBUS" (at 20 20 0)))')
        assert _find_facing_label(f, "VBUS", [12, 20], orientation=180) is None

    def test_facing_label_vertical_pins(self, tmp_path):
        # Pin pointing up (90; outward is -y on the sheet) with a label above it at 270.
        f = tmp_path / "s.kicad_sch"
        f.write_text('(kicad_sch (label "SDA" (at 30 10 270)))')
        assert _find_facing_label(f, "SDA", [30, 20], orientation=90) == [30.0, 10.0]
        assert _find_facing_label(f, "SDA", [30, 0], orientation=90) is None

    def test_field_positions_two_pin_vertical(self):
        # pins stacked vertically -> labels go left/right
        pins = {"1": [0, 5], "2": [0, -5]}
        fp = _field_positions_for_pins(0, 0, pins)
        names = {n for n, *_ in fp}
        assert names == {"Reference", "Value"}
        ref = next(p for p in fp if p[0] == "Reference")
        assert ref[1] != 0  # x offset (left/right), y unchanged

    def test_field_positions_two_pin_horizontal(self):
        pins = {"1": [-5, 0], "2": [5, 0]}
        fp = _field_positions_for_pins(0, 0, pins)
        ref = next(p for p in fp if p[0] == "Reference")
        assert ref[1] == 0 and ref[2] != 0  # above/below

    def test_bbox_from_pins(self):
        bb = _bbox_from_pins({"1": [0, 0], "2": [10, 4]}, 5, 2)
        assert bb["x_min"] == -1.27 and bb["x_max"] == 11.27

    def test_bbox_from_pins_fallback(self):
        bb = _bbox_from_pins({}, 5, 5)
        assert bb == {"x_min": 2.46, "y_min": 2.46, "x_max": 7.54, "y_max": 7.54}


class TestParamValidation:
    def setup_method(self):
        self.c = SchematicBatchCommands(types.SimpleNamespace())

    def test_validation(self):
        assert self.c.batch_add_components({})["success"] is False
        assert (
            self.c.batch_add_components({"schematicPath": "/x"})["success"] is False
        )  # no components
        assert self.c.batch_edit_schematic_components({"schematicPath": "/x"})["success"] is False
        assert (
            self.c.replace_schematic_component({"schematicPath": "/x", "reference": "R1"})[
                "success"
            ]
            is False
        )
        assert self.c.batch_add_no_connects({"schematicPath": "/x"})["success"] is False
        assert self.c.batch_connect({"schematicPath": "/x"})["success"] is False
        assert self.c.batch_add_and_connect({"schematicPath": "/x"})["success"] is False


class TestBatchEdit:
    def test_aggregates_results(self):
        calls = []

        def fake_edit(params):
            calls.append(params)
            ref = params["reference"]
            if ref == "BAD":
                return {"success": False, "message": "nope"}
            return {"success": True, "updated": {"value": params.get("value")}}

        iface = types.SimpleNamespace(_handle_edit_schematic_component=fake_edit)
        c = SchematicBatchCommands(iface)
        r = c.batch_edit_schematic_components(
            {
                "schematicPath": "/x.kicad_sch",
                "components": {"R1": {"value": "10k"}, "BAD": {"value": "x"}},
            }
        )
        assert r["updated_count"] == 1
        assert r["error_count"] == 1
        assert r["success"] is False
        # sub-handler received merged params
        assert any(c_["reference"] == "R1" and c_["value"] == "10k" for c_ in calls)


class TestBatchAddNoConnects:
    def test_happy_and_fallback(self, monkeypatch):
        fake_loc = types.SimpleNamespace(
            get_pin_location=lambda p, ref, pin: [10.0, 20.0] if pin == "1" else None,
            get_all_symbol_pins=lambda p, ref: {"1": [10.0, 20.0]},  # single-pin fallback
        )
        added = []
        fake_wm = types.SimpleNamespace(add_no_connect=lambda p, loc: added.append(loc) or True)
        monkeypatch.setattr(sb, "PinLocator", lambda: fake_loc)
        monkeypatch.setattr(sb, "WireManager", fake_wm)

        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_add_no_connects(
            {
                "schematicPath": "/x.kicad_sch",
                "pins": [
                    {"componentRef": "U1", "pinName": "1"},
                    {"componentRef": "TP1", "pinName": "9"},
                ],
            }
        )
        assert r["success"] is True  # both succeed (2nd via single-pin fallback)
        assert len(r["placed"]) == 2
        assert len(added) == 2


class TestBatchConnect:
    def test_places_label(self, monkeypatch, tmp_path):
        f = tmp_path / "x.kicad_sch"
        f.write_text("(kicad_sch)")
        fake_loc = types.SimpleNamespace(
            get_pin_location=lambda p, ref, pin: [10.0, 20.0],
            get_pin_angle=lambda p, ref, pin: 0,
            get_all_symbol_pins=lambda p, ref: {"1": [10.0, 20.0]},
        )
        labels = []
        fake_wm = types.SimpleNamespace(
            add_labels_and_wires=lambda p, new_labels, wires, **k: labels.extend(
                (net, orientation) for net, _pos, _kind, orientation in new_labels
            )
            or True,
            add_wire=lambda *a: True,
            delete_label=lambda *a, **k: True,
        )
        monkeypatch.setattr(sb, "PinLocator", lambda: fake_loc)
        monkeypatch.setattr(sb, "WireManager", fake_wm)
        monkeypatch.setattr(sb, "_find_facing_label", lambda *a, **k: None)

        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_connect({"schematicPath": str(f), "connections": {"R1": {"1": "SDA"}}})
        assert r["success"] is True
        assert len(r["placed"]) == 1
        # A pin whose outward direction is 0 (pointing right) gets a label at 0:
        # KiCad renders angle 0 with `justify left`, i.e. text growing rightwards,
        # away from the symbol body. The label follows the pin, never turns back
        # over it.
        assert labels == [("SDA", 0)]

    def test_places_global_label(self, monkeypatch, tmp_path):
        f = tmp_path / "x.kicad_sch"
        f.write_text("(kicad_sch)")
        fake_loc = types.SimpleNamespace(
            get_pin_location=lambda p, ref, pin: [10.0, 20.0],
            get_pin_angle=lambda p, ref, pin: 0,
            get_all_symbol_pins=lambda p, ref: {"1": [10.0, 20.0]},
        )
        kinds = []
        fake_wm = types.SimpleNamespace(
            add_labels_and_wires=lambda p, new_labels, wires, **k: kinds.extend(
                kind for _net, _pos, kind, _angle in new_labels
            )
            or True,
            add_wire=lambda *a: True,
            delete_label=lambda *a, **k: True,
        )

        # _find_facing_label must NOT be consulted for global labels; make it raise if called.
        def _boom(*a, **k):
            raise AssertionError("facing-label lookup should be skipped for global labels")

        monkeypatch.setattr(sb, "PinLocator", lambda: fake_loc)
        monkeypatch.setattr(sb, "WireManager", fake_wm)
        monkeypatch.setattr(sb, "_find_facing_label", _boom)

        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_connect(
            {
                "schematicPath": str(f),
                "connections": {"U1": {"9": "GND"}},
                "labelType": "global_label",
            }
        )
        assert r["success"] is True
        assert kinds == ["global_label"]

    def test_rejects_invalid_label_type(self, tmp_path):
        f = tmp_path / "x.kicad_sch"
        f.write_text("(kicad_sch)")
        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_connect(
            {"schematicPath": str(f), "connections": {"R1": {"1": "X"}}, "labelType": "bogus"}
        )
        assert r["success"] is False
        assert "labelType" in r["message"]


class TestBatchAddUnits:
    """A multi-unit part is placed one entry per unit, all sharing a reference.

    Regression: batch_add_components ignored `unit` and always placed unit 1, so
    a five-unit FPGA needed five separate add_schematic_component calls — the
    round-trips the batch exists to avoid.
    """

    def _stub_loader(self, monkeypatch, tmp_path, calls):
        sch = tmp_path / "x.kicad_sch"
        sch.write_text("(kicad_sch)")

        def fake_add_component(self, path, library, name, **kwargs):
            calls.append((name, kwargs.get("unit"), kwargs.get("reference")))
            return True

        monkeypatch.setattr(sb.DynamicSymbolLoader, "add_component", fake_add_component)
        monkeypatch.setattr(
            sb,
            "PinLocator",
            lambda: types.SimpleNamespace(
                _schematic_cache={},
                get_all_symbol_pins=lambda p, ref: {},
            ),
        )
        monkeypatch.setattr(sb, "_find_placed_symbol_block", lambda *a, **k: (None, -1, -1))
        return sch

    def test_unit_is_passed_through(self, monkeypatch, tmp_path):
        calls = []
        sch = self._stub_loader(monkeypatch, tmp_path, calls)
        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_add_components(
            {
                "schematicPath": str(sch),
                "components": [
                    {"symbol": "FPGA:GW2A", "reference": "U201", "unit": 1},
                    {"symbol": "FPGA:GW2A", "reference": "U201", "unit": 4},
                ],
            }
        )
        assert r["added_count"] == 2
        assert calls == [("GW2A", 1, "U201"), ("GW2A", 4, "U201")]
        assert [e["unit"] for e in r["added"]] == [1, 4]

    def test_unit_defaults_to_one(self, monkeypatch, tmp_path):
        calls = []
        sch = self._stub_loader(monkeypatch, tmp_path, calls)
        c = SchematicBatchCommands(types.SimpleNamespace())
        c.batch_add_components(
            {
                "schematicPath": str(sch),
                "components": [{"symbol": "Device:R", "reference": "R1"}],
            }
        )
        assert calls == [("R", 1, "R1")]


class TestBatchAddAndConnect:
    def test_splits_nets_and_orchestrates(self):
        c = SchematicBatchCommands(types.SimpleNamespace())
        add_args = {}
        conn_args = {}

        def fake_add(params):
            add_args.update(params)
            return {
                "added_count": 1,
                "added": [{"index": 0, "reference": "R1"}],
                "errors": [],
                "placement_bbox": None,
            }

        def fake_connect(params):
            conn_args.update(params)
            return {"placed": [{"ref": "R1", "pin": "1", "net": "VCC"}], "failed": []}

        c.batch_add_components = fake_add
        c.batch_connect = fake_connect

        r = c.batch_add_and_connect(
            {
                "schematicPath": "/x.kicad_sch",
                "components": [{"symbol": "Device:R", "reference": "R1", "nets": {"1": "VCC"}}],
                "labelType": "global_label",
            }
        )
        assert r["success"] is True
        assert r["added_count"] == 1
        assert r["connected_count"] == 1
        # 'nets' stripped from the components passed to batch_add_components
        assert "nets" not in add_args["components"][0]
        # nets routed to batch_connect keyed by reference
        assert conn_args["connections"] == {"R1": {"1": "VCC"}}
        # labelType threaded through to batch_connect
        assert conn_args["labelType"] == "global_label"


class TestReplaceFieldRestore:
    """Regression: field restore after replace must be block-scoped.

    The old implementation regex-substituted the first matching
    (property "<name>" ...) in the WHOLE file, which for names like
    "Description" lives inside lib_symbols — corrupting an unrelated
    library symbol definition.
    """

    _SCH = """\
(kicad_sch (version 20250114) (generator "test")
  (uuid aaaaaaaa-0000-0000-0000-000000000020)
  (paper "A4")
  (lib_symbols
    (symbol "Connector_Generic:Conn_01x04"
      (property "Description" "LIBRARY TEXT"
        (at 0 0 0)
      )
    )
  )
  (symbol (lib_id "Device:D_TVS") (at 44.45 57.15 0)
    (uuid dddddddd-0000-0000-0000-000000000021)
    (property "Reference" "D1" (at 0 0 0))
    (property "Value" "SMBJ15A" (at 0 0 0))
    (property "Description" "OLD DESC" (at 0 0 0))
  )
  (sheet_instances (path "/" (page "1")))
)
"""

    _NEW_BLOCK = """  (symbol (lib_id "Device:D_Zener") (at 44.45 57.15 0)
    (uuid dddddddd-0000-0000-0000-000000000022)
    (property "Reference" "D1" (at 0 0 0))
    (property "Value" "SMBJ15A" (at 0 0 0))
    (property "Description" "" (at 0 0 0))
  )
"""

    def test_restore_delegates_to_block_scoped_editor(self, tmp_path, monkeypatch):
        sch = tmp_path / "board.kicad_sch"
        sch.write_text(self._SCH, encoding="utf-8")

        def fake_get_component(params):
            return {
                "success": True,
                "position": {"x": 44.45, "y": 57.15, "angle": 0},
                "fields": {
                    "Reference": {"value": "D1"},
                    "Value": {"value": "SMBJ15A"},
                    "Footprint": {"value": "Diode_SMD:D_SMB"},
                    "Description": {"value": "OLD DESC"},
                },
            }

        edit_calls = []

        def fake_edit(params):
            edit_calls.append(params)
            return {"success": True}

        def fake_add_component(self_loader, sch_file, *a, **kw):
            content = sch_file.read_text(encoding="utf-8")
            idx = content.rindex("  (sheet_instances")
            sch_file.write_text(
                content[:idx] + TestReplaceFieldRestore._NEW_BLOCK + content[idx:],
                encoding="utf-8",
            )
            return {"success": True}

        fake_loader_cls = type(
            "FakeLoader",
            (),
            {"__init__": lambda self, **kw: None, "add_component": fake_add_component},
        )
        monkeypatch.setattr(sb, "DynamicSymbolLoader", fake_loader_cls)
        fake_pins = types.SimpleNamespace(
            get_all_symbol_pins=lambda p, ref: {},
            get_symbol_pins=lambda p, sym: {},
        )
        monkeypatch.setattr(sb, "PinLocator", lambda: fake_pins)

        iface = types.SimpleNamespace(
            _handle_get_schematic_component=fake_get_component,
            _handle_edit_schematic_component=fake_edit,
        )
        c = SchematicBatchCommands(iface)
        r = c.replace_schematic_component(
            {
                "schematicPath": str(sch),
                "reference": "D1",
                "newSymbol": "Device:D_Zener",
            }
        )

        assert r["success"] is True
        # the library symbol definition must be untouched
        assert '"LIBRARY TEXT"' in sch.read_text(encoding="utf-8")
        # restoration went through the block-scoped editor with the old value
        assert len(edit_calls) == 1
        assert edit_calls[0]["reference"] == "D1"
        assert edit_calls[0]["properties"]["Description"] == {"value": "OLD DESC"}


class TestPwrFlagWarning:
    """#523: the batch_connect warning explains what a PWR_FLAG does instead of
    reading as an instruction to add one."""

    @staticmethod
    def _fake_schematic(monkeypatch, symbols):
        fake = types.ModuleType("skip")
        fake.Schematic = lambda path: types.SimpleNamespace(symbol=symbols)
        monkeypatch.setitem(sys.modules, "skip", fake)

    @staticmethod
    def _placed():
        return [
            {"ref": "R1", "pin": "1", "net": "VCC", "position": {"x": 0.0, "y": 0.0}},
            {"ref": "C1", "pin": "1", "net": "GND", "position": {"x": 10.0, "y": 0.0}},
        ]

    def test_warning_explains_the_flag_and_does_not_recommend_one(self, monkeypatch, tmp_path):
        self._fake_schematic(monkeypatch, [])
        locator = types.SimpleNamespace(get_pin_location=lambda *args, **kwargs: None)

        warnings = SchematicBatchCommands._pwr_flag_warnings(
            tmp_path / "s.kicad_sch", locator, self._placed()
        )

        assert len(warnings) == 1
        message = warnings[0]
        assert "VCC" in message and "GND" in message
        assert "marks a net as driven" in message
        assert "power pin not driven" in message
        assert "off the sheet" in message
        assert "connector" in message and "battery" in message
        assert "regulator" not in message
        assert "power symbol" in message
        assert "Add a PWR_FLAG" not in message

    def test_a_flag_on_the_power_net_silences_the_warning(self, monkeypatch, tmp_path):
        flag = types.SimpleNamespace(
            lib_id=types.SimpleNamespace(value="power:PWR_FLAG"),
            property=types.SimpleNamespace(Reference=types.SimpleNamespace(value="#FLG01")),
        )
        self._fake_schematic(monkeypatch, [flag])
        locator = types.SimpleNamespace(get_pin_location=lambda path, ref, pin: (0.0, 0.0))
        placed = [{"ref": "R1", "pin": "1", "net": "VCC", "position": {"x": 0.0, "y": 0.0}}]

        assert (
            SchematicBatchCommands._pwr_flag_warnings(tmp_path / "s.kicad_sch", locator, placed)
            == []
        )


class TestBatchSchematicFromFile:
    """File-driven batch (batch_schematic_from_file): a JSON script on disk drives
    paper / components / connect passes / no-connects in one call, so payloads too
    large for a single tool call can still be applied atomically."""

    def test_requires_schematic_path(self):
        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_schematic_from_file({"scriptPath": "/x.json"})
        assert r["success"] is False
        assert "schematicPath" in r["message"]

    def test_requires_script_path(self):
        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_schematic_from_file({"schematicPath": "/x.kicad_sch"})
        assert r["success"] is False
        assert "scriptPath" in r["message"]

    def test_missing_file(self):
        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_schematic_from_file(
            {"schematicPath": "/x.kicad_sch", "scriptPath": "/nope/none.json"}
        )
        assert r["success"] is False
        assert "not found" in r["message"]

    def test_invalid_json(self, tmp_path):
        f = tmp_path / "script.json"
        f.write_text("{not json", encoding="utf-8")
        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_schematic_from_file(
            {"schematicPath": "/x.kicad_sch", "scriptPath": str(f)}
        )
        assert r["success"] is False
        assert "invalid JSON" in r["message"]

    def test_root_must_be_object(self, tmp_path):
        f = tmp_path / "script.json"
        f.write_text("[1, 2, 3]", encoding="utf-8")
        c = SchematicBatchCommands(types.SimpleNamespace())
        r = c.batch_schematic_from_file(
            {"schematicPath": "/x.kicad_sch", "scriptPath": str(f)}
        )
        assert r["success"] is False
        assert "object" in r["message"]

    def test_full_script_runs_steps_in_order(self, tmp_path):
        paper_calls = []

        def fake_handler(name, params):
            paper_calls.append((name, params))
            return {"success": True}

        c = SchematicBatchCommands(types.SimpleNamespace(handle_command=fake_handler))

        script = {
            "paper": "A2",
            "components": [{"symbol": "Device:R", "reference": "R1"}],
            "connect": [
                {
                    "labelType": "global_label",
                    "stubLength": 0,
                    "connections": {"R1": {"1": "N1"}},
                },
                {"labelType": "label", "connections": {"R1": {"2": "+3V3"}}},
            ],
            "no_connects": [{"componentRef": "U3", "pinName": "15"}],
        }
        f = tmp_path / "script.json"
        f.write_text(json.dumps(script), encoding="utf-8")

        add_args = {}
        conn_calls = []
        nc_args = {}

        def fake_add(p):
            add_args.update(p)
            return {"success": True, "added_count": 1, "error_count": 0, "errors": []}

        def fake_connect(p):
            conn_calls.append(p)
            return {
                "success": True,
                "placed": [{"ref": "R1", "pin": "1", "net": "N1"}],
                "failed": [],
            }

        def fake_nc(p):
            nc_args.update(p)
            return {"success": True, "placed": [{"componentRef": "U3"}], "failed": []}

        c.batch_add_components = fake_add
        c.batch_connect = fake_connect
        c.batch_add_no_connects = fake_nc

        r = c.batch_schematic_from_file(
            {"schematicPath": "/x.kicad_sch", "scriptPath": str(f)}
        )

        assert r["success"] is True
        assert r["connected_total"] == 2
        assert [s["step"] for s in r["steps"]] == [
            "paper",
            "components",
            "connect[0]",
            "connect[1]",
            "no_connects",
        ]
        # paper forwarded through the interface dispatcher
        assert paper_calls == [
            ("set_schematic_paper", {"schematicPath": "/x.kicad_sch", "paper": "A2"})
        ]
        # components passed straight through
        assert add_args["components"] == script["components"]
        # each connect pass keeps its own label type / stub length
        assert [p["labelType"] for p in conn_calls] == ["global_label", "label"]
        assert conn_calls[0]["stubLength"] == 0
        # no-connects forwarded
        assert nc_args["pins"] == script["no_connects"]

    def test_connections_shorthand_is_one_pass(self, tmp_path):
        f = tmp_path / "s.json"
        f.write_text(
            json.dumps(
                {"connections": {"R1": {"1": "N1"}}, "labelType": "global_label"}
            ),
            encoding="utf-8",
        )
        c = SchematicBatchCommands(types.SimpleNamespace())
        conn_calls = []
        c.batch_connect = lambda p: (
            conn_calls.append(p)
            or {"success": True, "placed": [{"ref": "R1"}], "failed": []}
        )

        r = c.batch_schematic_from_file(
            {"schematicPath": "/x.kicad_sch", "scriptPath": str(f)}
        )

        assert r["success"] is True
        assert len(conn_calls) == 1
        assert conn_calls[0]["labelType"] == "global_label"
        assert conn_calls[0]["connections"] == {"R1": {"1": "N1"}}

    def test_failures_are_collected(self, tmp_path):
        f = tmp_path / "s.json"
        f.write_text(
            json.dumps({"connect": [{"connections": {"R1": {"1": "N1"}}}]}),
            encoding="utf-8",
        )
        c = SchematicBatchCommands(types.SimpleNamespace())
        c.batch_connect = lambda p: {
            "success": True,
            "placed": [],
            "failed": [{"ref": "R1", "pin": "1", "error": "no pin"}],
        }

        r = c.batch_schematic_from_file(
            {"schematicPath": "/x.kicad_sch", "scriptPath": str(f)}
        )

        assert r["success"] is False
        assert len(r["failures"]) == 1
        assert r["failures"][0]["step"] == "connect[0]"

    def test_delete_and_moves_are_dispatched(self, tmp_path):
        dispatched = []

        def fake_handler(name, params):
            dispatched.append((name, params))
            if name == "batch_move_schematic_components":
                return {"success": True, "moved_count": len(params["moves"])}
            return {"success": True}

        c = SchematicBatchCommands(types.SimpleNamespace(handle_command=fake_handler))

        script = {
            "delete": ["U1", {"reference": "U2", "deleteAttachedLabels": True}],
            "moves": [
                {"reference": "U10", "x": 260.0, "y": 165.1},
                {"reference": "J2", "x": 53.34, "y": 120.0},
            ],
        }
        f = tmp_path / "s.json"
        f.write_text(json.dumps(script), encoding="utf-8")

        r = c.batch_schematic_from_file(
            {"schematicPath": "/x.kicad_sch", "scriptPath": str(f)}
        )

        assert r["success"] is True
        assert [s["step"] for s in r["steps"]] == ["delete", "moves"]

        delete_calls = [p for n, p in dispatched if n == "delete_schematic_component"]
        assert [p["reference"] for p in delete_calls] == ["U1", "U2"]
        # deleteAttachedLabels is forwarded only when the script sets it
        assert "deleteAttachedLabels" not in delete_calls[0]
        assert delete_calls[1]["deleteAttachedLabels"] is True

        move_calls = [p for n, p in dispatched if n == "batch_move_schematic_components"]
        assert len(move_calls) == 1
        assert move_calls[0]["moves"] == script["moves"]

    def test_delete_failure_marks_summary_failed(self, tmp_path):
        def fake_handler(name, params):
            return {"success": False, "message": "not found"}

        c = SchematicBatchCommands(types.SimpleNamespace(handle_command=fake_handler))
        f = tmp_path / "s.json"
        f.write_text(json.dumps({"delete": ["NOPE"]}), encoding="utf-8")

        r = c.batch_schematic_from_file(
            {"schematicPath": "/x.kicad_sch", "scriptPath": str(f)}
        )

        assert r["success"] is False
        assert r["failures"][0]["step"] == "delete"

    def test_clear_wipes_connectivity_but_keeps_lib_symbols(self, tmp_path):
        sch = tmp_path / "s.kicad_sch"
        sch.write_text(
            '(kicad_sch (version 20250114)\n'
            "  (lib_symbols\n"
            '    (symbol "Device:R" (property "Reference" "R"))\n'
            "  )\n"
            "  (wire (pts (xy 0 0) (xy 10 0)))\n"
            '  (global_label "BUS0" (at 0 0 0))\n'
            '  (label "Q1" (at 10 0 0))\n'
            "  (junction (at 0 0))\n"
            "  (no_connect (at 5 5))\n"
            ")\n",
            encoding="utf-8",
        )
        c = SchematicBatchCommands(types.SimpleNamespace())
        f = tmp_path / "s.json"
        f.write_text(json.dumps({"clear": True}), encoding="utf-8")

        r = c.batch_schematic_from_file(
            {"schematicPath": str(sch), "scriptPath": str(f)}
        )

        assert r["success"] is True
        assert r["steps"][0]["step"] == "clear"
        assert r["steps"][0]["removed"] == 5

        text = sch.read_text(encoding="utf-8")
        for gone in ("(wire ", "global_label", '(label "Q1"', "junction", "no_connect"):
            assert gone not in text
        # the embedded library definition survives the wipe
        assert "(lib_symbols" in text and "Device:R" in text
