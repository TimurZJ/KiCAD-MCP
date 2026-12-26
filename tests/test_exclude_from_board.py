"""Power/flag symbols are excluded from the board automatically.

KiCad's "Exclude from board" checkbox is the ``(on_board no)`` token on a
placed symbol. Virtual power/flag symbols (``power:*``, ``#PWR*``, ``#FLG*``,
``*PWR_FLAG``) have no PCB footprint, so leaving them ``on_board yes`` makes
"Update PCB from Schematic" (F8) and ``kicad-cli pcb drc --schematic-parity``
report a missing footprint for every ground symbol.

These tests pin the three pieces:

* :func:`utils.power_reference.is_flag_or_power_symbol` /
  :func:`resolve_exclude_from_board` — the detection and the explicit override;
* ``DynamicSymbolLoader.create_component_instance`` — the ``(on_board ...)`` /
  ``(in_bom ...)`` tokens it writes;
* ``_handle_edit_schematic_component`` — rewriting the flag in place, or
  inserting it when the symbol has none.
"""

import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from utils.power_reference import (  # noqa: E402
    is_flag_or_power_symbol,
    resolve_exclude_from_board,
)

TEMPLATES_DIR = Path(__file__).parent.parent / "python" / "templates"
EMPTY_SCH = TEMPLATES_DIR / "empty.kicad_sch"


# A schematic with one ordinary part (R1) carrying the historical flags.
_R1_SCHEMATIC = """(kicad_sch (version 20250114) (generator "test")
  (lib_symbols
    (symbol "Device:R" (pin_names (offset 0)) (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "R" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Value" "R" (at 0 0 0) (effects (font (size 1.27 1.27))))
    )
  )
  (symbol (lib_id "Device:R") (at 100 100 0) (unit 1)
    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)
    (uuid "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    (property "Reference" "R1" (at 100 97 0) (effects (font (size 1.27 1.27))))
    (property "Value" "10k" (at 100 103 0) (effects (font (size 1.27 1.27))))
    (instances (project "test" (path "/" (reference "R1") (unit 1))))
  )
  (sheet_instances (path "/" (page "1")))
)
"""

# Same part but with no (on_board ...) token at all — the insert path.
_R1_NO_FLAG = _R1_SCHEMATIC.replace("(exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)",
                                    "(exclude_from_sim no) (in_bom yes) (dnp no)")


def _write(tmp_path: Any, name: str, content: str) -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Detection / resolution helper
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestDetection:
    def test_power_library_is_a_flag(self) -> None:
        assert is_flag_or_power_symbol(None, Path("/nope.kicad_sch"), "power", "GND")

    def test_pwr_flag_name_is_a_flag(self) -> None:
        assert is_flag_or_power_symbol(None, Path("/nope.kicad_sch"), "MyLib", "PWR_FLAG")

    def test_flag_reference_prefix_is_a_flag(self) -> None:
        assert is_flag_or_power_symbol(
            None, Path("/nope.kicad_sch"), "Device", "R", reference="#PWR01"
        )
        assert is_flag_or_power_symbol(
            None, Path("/nope.kicad_sch"), "Device", "R", reference="#FLG02"
        )

    def test_ordinary_part_is_not_a_flag(self) -> None:
        assert not is_flag_or_power_symbol(
            None, Path("/nope.kicad_sch"), "Device", "R", reference="R1"
        )

    def test_explicit_true_overrides(self) -> None:
        assert resolve_exclude_from_board(
            None, Path("/nope.kicad_sch"), "Device", "R", "R1", explicit=True
        )

    def test_explicit_false_overrides_power(self) -> None:
        assert not resolve_exclude_from_board(
            None, Path("/nope.kicad_sch"), "power", "GND", "#PWR01", explicit=False
        )

    def test_default_follows_detection(self) -> None:
        assert resolve_exclude_from_board(None, Path("/nope.kicad_sch"), "power", "+5V")
        assert not resolve_exclude_from_board(
            None, Path("/nope.kicad_sch"), "Device", "C", "C1"
        )


# ---------------------------------------------------------------------------
# create_component_instance writes the flags
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestWriter:
    def _place(self, tmp_path: Any, **kwargs: Any) -> str:
        from commands.dynamic_symbol_loader import DynamicSymbolLoader

        sch = tmp_path / "test.kicad_sch"
        shutil.copy(EMPTY_SCH, sch)
        loader = DynamicSymbolLoader()
        loader.create_component_instance(sch, x=10, y=10, **kwargs)
        return sch.read_text(encoding="utf-8")

    def test_power_symbol_is_excluded(self, tmp_path: Any) -> None:
        content = self._place(
            tmp_path, library_name="power", symbol_name="GND", reference="#PWR01"
        )
        assert "(on_board no)" in content
        assert "(in_bom no)" in content

    def test_ordinary_part_stays_on_board(self, tmp_path: Any) -> None:
        content = self._place(
            tmp_path, library_name="Device", symbol_name="R", reference="R1", value="10k"
        )
        assert "(on_board yes)" in content
        assert "(in_bom yes)" in content

    def test_flag_name_is_excluded(self, tmp_path: Any) -> None:
        content = self._place(
            tmp_path, library_name="MyLib", symbol_name="PWR_FLAG", reference="#FLG01"
        )
        assert "(on_board no)" in content

    def test_explicit_exclude_on_ordinary_part(self, tmp_path: Any) -> None:
        content = self._place(
            tmp_path,
            library_name="Device",
            symbol_name="R",
            reference="R1",
            exclude_from_board=True,
        )
        assert "(on_board no)" in content

    def test_explicit_include_on_power_symbol(self, tmp_path: Any) -> None:
        content = self._place(
            tmp_path,
            library_name="power",
            symbol_name="GND",
            reference="#PWR01",
            exclude_from_board=False,
        )
        assert "(on_board yes)" in content


# ---------------------------------------------------------------------------
# edit_schematic_component rewrites / inserts the flag
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestEditor:
    def _edit(self, sch: Path, **params: Any) -> dict:
        from kicad_interface import KiCADInterface

        iface = KiCADInterface()
        return iface._handle_edit_schematic_component(
            {"schematicPath": str(sch), "reference": "R1", **params}
        )

    def test_edit_sets_on_board_no(self, tmp_path: Any) -> None:
        sch = _write(tmp_path, "r1.kicad_sch", _R1_SCHEMATIC)
        result = self._edit(sch, excludeFromBoard=True)
        assert result["success"], result
        assert result["updated"]["excludeFromBoard"] is True
        assert "(on_board no)" in sch.read_text(encoding="utf-8")

    def test_edit_sets_on_board_yes(self, tmp_path: Any) -> None:
        sch = _write(tmp_path, "r1.kicad_sch", _R1_SCHEMATIC.replace("(on_board yes)", "(on_board no)"))
        result = self._edit(sch, excludeFromBoard=False)
        assert result["success"], result
        assert "(on_board yes)" in sch.read_text(encoding="utf-8")

    def test_edit_inserts_flag_when_absent(self, tmp_path: Any) -> None:
        sch = _write(tmp_path, "r1.kicad_sch", _R1_NO_FLAG)
        result = self._edit(sch, excludeFromBoard=True)
        assert result["success"], result
        content = sch.read_text(encoding="utf-8")
        # Inserted once on the placed symbol; the library definition is untouched.
        assert content.count("(on_board no)") == 1
        assert "(on_board yes)" in content


# ---------------------------------------------------------------------------
# schema surfaces advertise the option
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_mcp_schema_advertises_exclude_from_board() -> None:
    import json

    path = Path(__file__).parent.parent / "python" / "schemas" / "tool_schemas_mcp.json"
    tools = {t["name"]: t for t in json.loads(path.read_text(encoding="utf-8"))}

    add_props = tools["add_schematic_component"]["inputSchema"]["properties"]
    assert "excludeFromBoard" in add_props

    edit_props = tools["edit_schematic_component"]["inputSchema"]["properties"]
    assert "excludeFromBoard" in edit_props

    batch_item = tools["batch_add_components"]["inputSchema"]["properties"]["components"]["items"]
    assert "excludeFromBoard" in batch_item["properties"]

    addc_item = tools["batch_add_and_connect"]["inputSchema"]["properties"]["components"]["items"]
    assert "excludeFromBoard" in addc_item["properties"]


@pytest.mark.unit
def test_jsonrpc_schema_advertises_exclude_from_board() -> None:
    from schemas.tool_schemas import TOOL_SCHEMAS

    props = TOOL_SCHEMAS["add_schematic_component"]["inputSchema"]["properties"]
    assert "excludeFromBoard" in props
