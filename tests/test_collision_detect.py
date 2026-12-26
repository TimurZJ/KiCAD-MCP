"""Unit tests for commands/collision_detect.py (geometric collisions + ERC wrapper).

The geometry engine is pure text-in / dict-out, so no KiCad install is needed.
The ERC wrapper is tested for its error paths; a real kicad-cli run is exercised
only when the binary is present.
"""

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands.collision_detect import (  # noqa: E402
    detect_schematic_collisions,
    run_schematic_erc,
)

# A minimal library symbol: a 10x10 body (unit 0 graphics) with two pins (unit 1).
_BOX_LIB = """  (lib_symbols
    (symbol "Device:Box"
      (symbol "Box_0_1"
        (rectangle (start -5 -5) (end 5 5))
      )
      (symbol "Box_1_1"
        (pin passive line (at -7.62 0 0) (length 2.54) (name "A") (number "1"))
        (pin passive line (at 7.62 0 180) (length 2.54) (name "B") (number "2"))
      )
    )
  )
"""


def _sym(ref, x, y):
    return (
        f'  (symbol (lib_id "Device:Box") (at {x} {y} 0) (unit 1)\n'
        f'    (property "Reference" "{ref}")\n'
        f'    (property "Value" "Box")\n'
        f"  )\n"
    )


def _write(tmp_path, body):
    p = tmp_path / "s.kicad_sch"
    p.write_text(
        '(kicad_sch (version 20250114) (generator "test")\n'
        "  (uuid 11111111-1111-1111-1111-111111111111)\n"
        '  (paper "A4")\n' + _BOX_LIB + body + '  (sheet_instances (path "/" (page "1")))\n)\n',
        encoding="utf-8",
    )
    return str(p)


def _types(result):
    return [c["type"] for c in result["collisions"]]


def test_overlapping_symbols_are_reported(tmp_path):
    path = _write(tmp_path, _sym("U1", 50, 50) + _sym("U2", 53, 50))
    r = detect_schematic_collisions({"schematicPath": path})
    assert r["success"] is True
    assert "symbol_vs_symbol" in _types(r)


def test_coincident_labels_are_reported(tmp_path):
    body = _sym("U1", 50, 50) + '  (global_label "N1" (at 60 50 0))\n  (global_label "N2" (at 60 50 180))\n'
    path = _write(tmp_path, body)
    r = detect_schematic_collisions({"schematicPath": path})
    assert any("global_label_vs_global_label" == t for t in _types(r))


def test_text_over_symbol_is_ignored(tmp_path):
    # A free text element sits right on the symbol body; text must never collide.
    body = _sym("U1", 50, 50) + '  (text "LONG FREE TEXT" (at 50 50 0))\n'
    path = _write(tmp_path, body)
    r = detect_schematic_collisions({"schematicPath": path})
    assert r["collision_count"] == 0


def test_label_on_own_pin_is_not_a_collision(tmp_path):
    # U1's pin 1 is at (42.38, 50); a label snapped there is its connection.
    body = _sym("U1", 50, 50) + '  (global_label "SIG" (at 42.38 50 0))\n'
    path = _write(tmp_path, body)
    r = detect_schematic_collisions({"schematicPath": path})
    assert r["collision_count"] == 0


def test_wire_crossing_a_body_is_reported(tmp_path):
    body = _sym("U1", 50, 50) + "  (wire (pts (xy 40 50) (xy 70 50)))\n"
    path = _write(tmp_path, body)
    r = detect_schematic_collisions({"schematicPath": path})
    assert "wire_vs_symbol" in _types(r)


def test_duplicate_pin_coordinates_are_reported(tmp_path):
    # Two identical symbols at the same spot -> pins land on the same points.
    path = _write(tmp_path, _sym("U1", 50, 50) + _sym("U2", 50, 50))
    r = detect_schematic_collisions({"schematicPath": path})
    assert "pin_vs_pin" in _types(r)


def test_power_flags_can_be_ignored(tmp_path):
    body = _sym("U1", 50, 50) + _sym("#PWR01", 50, 50)
    path = _write(tmp_path, body)
    with_flag = detect_schematic_collisions({"schematicPath": path, "ignore_power_flags": False})
    without_flag = detect_schematic_collisions({"schematicPath": path, "ignore_power_flags": True})
    assert with_flag["checked_items"] > without_flag["checked_items"]


def test_missing_file_is_an_error():
    r = detect_schematic_collisions({"schematicPath": "/nope/none.kicad_sch"})
    assert r["success"] is False
    assert "not found" in r["message"]


def test_missing_schematic_path_is_an_error():
    r = detect_schematic_collisions({})
    assert r["success"] is False
    assert "schematicPath" in r["message"]


def test_erc_missing_file_is_an_error():
    r = run_schematic_erc({"schematicPath": "/nope/none.kicad_sch"})
    assert r["success"] is False


def test_erc_missing_kicad_cli_is_an_error(tmp_path, monkeypatch):
    import commands.collision_detect as cd

    path = _write(tmp_path, _sym("U1", 50, 50))
    monkeypatch.setattr(cd, "_find_kicad_cli", lambda: None)
    r = run_schematic_erc({"schematicPath": path})
    assert r["success"] is False
    assert "kicad-cli" in r["message"]


def test_erc_parses_kicad_cli_json(tmp_path, monkeypatch):
    import commands.collision_detect as cd
    import json

    path = _write(tmp_path, _sym("U1", 50, 50))

    class _Proc:
        stderr = ""
        returncode = 5

    def fake_run(cmd, **kwargs):
        # cmd: [kicad-cli, sch, erc, --format, json, <sev>, --output, <out>, <sch>]
        out = cmd[cmd.index("--output") + 1]
        Path(out).write_text(
            json.dumps(
                {
                    "violations": [
                        {
                            "type": "multiple_net_names",
                            "severity": "error",
                            "description": "Two labels on one net",
                            "items": [{"pos": {"x": 10.0, "y": 20.0}}],
                        }
                    ],
                    "sheets": [
                        {
                            "violations": [
                                {
                                    "type": "pin_not_connected",
                                    "severity": "warning",
                                    "description": "Pin not connected",
                                }
                            ]
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return _Proc()

    import subprocess as _subprocess

    monkeypatch.setattr(cd, "_find_kicad_cli", lambda: "/usr/bin/kicad-cli")
    monkeypatch.setattr(_subprocess, "run", fake_run)

    r = run_schematic_erc({"schematicPath": path})
    assert r["success"] is True
    assert r["violation_count"] == 2
    assert r["type_counts"] == {"multiple_net_names": 1, "pin_not_connected": 1}
    assert r["severity_counts"]["error"] == 1 and r["severity_counts"]["warning"] == 1
    assert r["violations"][0]["location"] == {"x": 10.0, "y": 20.0}


def test_real_kicad_cli_if_present(tmp_path):
    if not shutil.which("kicad-cli"):
        return  # nothing to exercise
    path = _write(tmp_path, _sym("U1", 50, 50))
    r = run_schematic_erc({"schematicPath": path})
    assert r["success"] is True
    assert "violation_count" in r
