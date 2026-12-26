"""Regression tests for the lib_symbol paren-balance bug.

A symbol whose closing ``)`` shares a line with the closing ``)`` of its
enclosing library — KiCad and kipart both write ``(embedded_fonts no)))`` — used
to be extracted one ``)`` too long, so ``add_schematic_component`` wrote a
schematic whose top-level form closed early. KiCad and kicad-skip then reject the
whole sheet ("Too many closing brackets" / "Content after the top-level form
closed"). These tests pin the fix (string-aware slicing) and the guard that
refuses to write an unbalanced file.
"""

import sys
from pathlib import Path

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

from commands.dynamic_symbol_loader import DynamicSymbolLoader  # noqa: E402
from utils.sexpr_format import balance, is_balanced  # noqa: E402

# A minimal library whose symbol close shares its line with the library close,
# exactly like the kipart output that triggered the bug.
LIB_SHARED_CLOSE = (
    "(kicad_symbol_lib\n"
    "  (version 20241209)\n"
    '  (symbol "DemoChip"\n'
    '    (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
    '    (symbol "DemoChip_1_1"\n'
    "      (pin power_in line (at -2.54 0 0) (length 2.54)\n"
    '        (name "VCC" (effects (font (size 1.27 1.27))))\n'
    '        (number "1" (effects (font (size 1.27 1.27))))))\n'
    "    (embedded_fonts no)))\n"
)

BLANK_SCH = (
    "(kicad_sch (version 20250114) (lib_symbols) " '(sheet_instances (path "/" (page "1"))))\n'
)


def test_balance_helpers_ignore_quoted_parens():
    assert balance("(a (b) (c))") == 0
    assert is_balanced("(a (b) (c))")
    assert balance("(a (b)") == 1
    assert balance("(a (b)))") == -1
    # A paren inside a quoted token is text, not structure.
    assert balance('(name "PA13(JTMS"') == 1
    assert is_balanced('(property "Description" "a ( b )")')


def test_extract_symbol_block_drops_the_library_closing_paren():
    block = DynamicSymbolLoader()._extract_symbol_block(LIB_SHARED_CLOSE, "DemoChip")
    assert block is not None
    assert block.startswith('(symbol "DemoChip"')
    # The library's trailing ) must NOT be part of the symbol block.
    assert block.endswith("(embedded_fonts no))")
    assert not block.endswith(")))")
    assert balance(block) == 0


def test_extract_symbol_block_returns_a_subunit_by_its_full_name():
    loader = DynamicSymbolLoader()
    sub = loader._extract_symbol_block(LIB_SHARED_CLOSE, "DemoChip_1_1")
    assert sub is not None
    assert sub.startswith('(symbol "DemoChip_1_1"')
    assert is_balanced(sub)


def test_inject_refuses_an_unbalanced_symbol_block(tmp_path, monkeypatch):
    schematic = tmp_path / "sch.kicad_sch"
    schematic.write_text(BLANK_SCH, encoding="utf-8")

    loader = DynamicSymbolLoader()
    # One ) too many, as the old line-based extraction produced.
    monkeypatch.setattr(
        loader,
        "extract_symbol_from_library",
        lambda *_a: '(symbol "Lib:Bad" (property "Reference" "U"))))',
    )
    with pytest.raises(ValueError):
        loader.inject_symbol_into_schematic(schematic, "Lib", "Bad")
    # Nothing was written.
    assert schematic.read_text(encoding="utf-8") == BLANK_SCH


def test_injection_with_shared_close_stays_balanced(tmp_path, monkeypatch):
    schematic = tmp_path / "sch.kicad_sch"
    schematic.write_text(BLANK_SCH, encoding="utf-8")

    lib = tmp_path / "DemoLib.kicad_sym"
    lib.write_text(LIB_SHARED_CLOSE, encoding="utf-8")

    loader = DynamicSymbolLoader()
    monkeypatch.setattr(loader, "find_library_file", lambda _name: lib)
    assert loader.inject_symbol_into_schematic(schematic, "DemoLib", "DemoChip") is True

    result = schematic.read_text(encoding="utf-8")
    assert is_balanced(result)
    assert '(symbol "DemoLib:DemoChip"' in result
