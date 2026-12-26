"""batch_replace_net_labels and batch_rename_net_label.

batch_connect's ``replace=True`` used to clear only same-named labels, so a pin
re-netted with a different net kept the old global/hierarchical label stacked
under the new one (a silent short of the two nets). ``batch_replace_net_labels``
makes the full clear explicit, and ``batch_rename_net_label`` rewrites a net
name everywhere on the sheet.
"""

import sys
from pathlib import Path

import sexpdata

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands.schematic_batch import SchematicBatchCommands  # noqa: E402
from commands.wire_manager import WireManager  # noqa: E402

FONT = "(effects (font (size 1.27 1.27)))"
LIB = f"""  (lib_symbols
    (symbol "T:R" (pin_names (offset 0)) (in_bom yes) (on_board yes)
      (property "Reference" "R" (at 0 2.54 0) {FONT})
      (property "Value" "R" (at 0 -2.54 0) {FONT})
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "R_1_1"
        (pin passive line (at -1.27 0 0) (length 0) (name "~" {FONT}) (number "1" {FONT}))
        (pin passive line (at 1.27 0 180) (length 0) (name "~" {FONT}) (number "2" {FONT}))
      )
    )
  )
"""


def _sym(ref, uuid, x, y):
    return f"""  (symbol (lib_id "T:R") (at {x} {y} 0) (unit 1) (in_bom yes) (on_board yes) (dnp no) (uuid "{uuid}")
    (property "Reference" "{ref}" (at {x} {y - 3} 0) {FONT})
    (property "Value" "10k" (at {x} {y + 3} 0) {FONT})
    (property "Footprint" "" (at {x} {y} 0) (effects (font (size 1.27 1.27)) hide))
    (property "Datasheet" "" (at {x} {y} 0) (effects (font (size 1.27 1.27)) hide))
    (pin "1" (uuid "{uuid[:-4]}0001"))
    (pin "2" (uuid "{uuid[:-4]}0002"))
    (instances (project "p" (path "/11111111-1111-1111-1111-111111111111" (reference "{ref}") (unit 1))))
  )
"""


def _sheet(tmp_path: Path, extra: str = "") -> Path:
    f = tmp_path / "p.kicad_sch"
    f.write_text(
        '(kicad_sch (version 20231120) (generator "eeschema") (generator_version "8.0")\n'
        '  (uuid "11111111-1111-1111-1111-111111111111")\n  (paper "A4")\n'
        + LIB
        + _sym("R1", "33333333-3333-3333-3333-333333330000", 100, 100)
        + _sym("R2", "44444444-4444-4444-4444-444444440000", 110, 100)
        + extra
        + '  (sheet_instances (path "/" (page "1")))\n)\n'
    )
    return f


_LABEL_KINDS = (
    sexpdata.Symbol("label"),
    sexpdata.Symbol("global_label"),
    sexpdata.Symbol("hierarchical_label"),
)


def _labels(path: Path):
    """Every net label on the sheet as (kind, text, (x, y))."""
    out = []
    for item in sexpdata.loads(path.read_text()):
        if not (isinstance(item, list) and item and item[0] in _LABEL_KINDS):
            continue
        at = next(
            (
                p
                for p in item[1:]
                if isinstance(p, list) and p and p[0] == sexpdata.Symbol("at")
            ),
            None,
        )
        out.append((str(item[0]), str(item[1]), (float(at[1]), float(at[2]))))
    return out


GLOBAL_OLD = (
    '  (global_label "OLD" (shape input) (at 101.27 100 0)'
    " (effects (font (size 1.27 1.27)) (justify left))"
    ' (uuid "88888888-8888-8888-8888-888888880000"))\n'
)


def test_label_to_clear_removes_a_global_label_of_another_net():
    """replace=True clears a global label of a *different* net at the position."""
    item = sexpdata.loads('(global_label "OTHER" (at 10 20 0))')
    assert WireManager._label_to_clear(item, "NEW", [10.0, 20.0], 0.5) is True
    assert WireManager._label_to_clear(item, "NEW", [11.0, 20.0], 0.5) is False


def test_replace_net_labels_clears_the_old_global_label(tmp_path):
    f = _sheet(tmp_path, extra=GLOBAL_OLD)
    assert [t for _, t, _ in _labels(f)] == ["OLD"]
    r = SchematicBatchCommands(None).batch_replace_net_labels(
        {
            "schematicPath": str(f),
            "connections": {"R1": {"2": "NEW"}},
            "labelType": "global_label",
        }
    )
    assert r["success"], r
    assert r.get("replaced") is True
    # The old global label is gone, not stacked under the new one.
    assert [t for _, t, _ in _labels(f)] == ["NEW"]


def test_rename_net_label_renames_every_kind(tmp_path):
    extra = (
        '  (label "NETX" (at 98.73 100 0)'
        " (effects (font (size 1.27 1.27)) (justify left bottom))"
        ' (uuid "99999999-9999-9999-9999-999999990000"))\n'
        '  (global_label "NETX" (shape input) (at 101.27 100 0)'
        " (effects (font (size 1.27 1.27)) (justify left))"
        ' (uuid "99999999-9999-9999-9999-999999990001"))\n'
    )
    f = _sheet(tmp_path, extra=extra)
    r = SchematicBatchCommands(None).batch_rename_net_label(
        {"schematicPath": str(f), "oldName": "NETX", "newName": "NETY"}
    )
    assert r["success"], r
    assert r["count"] == 2
    assert sorted(t for _, t, _ in _labels(f)) == ["NETY", "NETY"]


def test_rename_net_label_scoped_to_one_pin(tmp_path):
    extra = (
        '  (label "NETX" (at 98.73 100 0)'
        " (effects (font (size 1.27 1.27)) (justify left bottom))"
        ' (uuid "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaa0000"))\n'
        '  (label "NETX" (at 108.73 100 0)'
        " (effects (font (size 1.27 1.27)) (justify left bottom))"
        ' (uuid "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaa0001"))\n'
    )
    f = _sheet(tmp_path, extra=extra)
    r = SchematicBatchCommands(None).batch_rename_net_label(
        {
            "schematicPath": str(f),
            "oldName": "NETX",
            "newName": "NETY",
            "reference": "R1",
            "pin": "1",
        }
    )
    assert r["success"], r
    assert r["count"] == 1
    texts = {(x, y): t for _, t, (x, y) in _labels(f)}
    assert texts[(98.73, 100.0)] == "NETY"
    assert texts[(108.73, 100.0)] == "NETX"


def test_rename_net_label_rejects_a_bad_kind(tmp_path):
    f = _sheet(tmp_path)
    r = SchematicBatchCommands(None).batch_rename_net_label(
        {"schematicPath": str(f), "oldName": "A", "newName": "B", "labelType": "bogus"}
    )
    assert r["success"] is False
    assert "invalid labelType" in r["message"]
