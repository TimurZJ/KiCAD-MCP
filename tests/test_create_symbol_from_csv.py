"""create_symbol_from_csv: drive KiPart to build a .kicad_sym from a CSV pin list.

The tool is a thin, safe wrapper around the ``kipart`` command-line utility. The
unit tests pin the argument construction and every error path (missing kipart,
bad output path, non-zero exit, no output written); the last tests run the real
KiPart on the canonical example pin list (STM32F407VET6_Headers_KiPart.csv) and
check the library it writes, including through the real command dispatcher.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

import commands.kipart_symbol as kipart_symbol  # noqa: E402
from commands.kipart_symbol import (  # noqa: E402
    _build_args,
    create_symbol_from_csv,
    kipart_missing_message,
)

pytestmark = pytest.mark.unit

# The canonical example pin list, trimmed to two units of four pins. Same shape
# as STM32F407VET6_Headers_KiPart.csv: a part-name row, the Pin/Name/Type/Side/
# Unit header, then one pin per row.
EXAMPLE_CSV = """\
STM32F407VET6_Board_Headers,,J,STM32F407VET6_Headers
Pin,Name,Type,Side,Unit
1,3.3V,power_out,left,J9
2,GND,power_in,right,J9
3,PC13_GPIO_PC13,bidirectional,left,J9
4,PE6_GPIO_PE6,bidirectional,right,J9
1,GND,power_in,left,J10
2,5V,power_out,right,J10
3,PA3_GPIO_USART2_RX,bidirectional,left,J10
4,PA5_GPIO_SPI1_SCK,bidirectional,right,J10
"""

_HAS_KIPART = kipart_symbol._kipart_command() is not None


class TestArgumentConstruction:
    def test_boolean_and_enum_flags(self):
        args = _build_args(
            {"merge": True, "overwrite": True, "ccw": True, "sort": "num", "side": "left"},
            Path("in.csv"),
            Path("out.kicad_sym"),
        )
        assert args[:2] == ["-o", "out.kicad_sym"]
        for flag in ("-m", "-w", "--ccw"):
            assert flag in args
        assert args[args.index("-s") : args.index("-s") + 2] == ["-s", "num"]
        assert args[args.index("--side") : args.index("--side") + 2] == ["--side", "left"]
        assert args[-1] == "in.csv"  # input file is last

    def test_unknown_enum_is_dropped(self):
        # A value outside the allowed set must not reach kipart (it would abort).
        args = _build_args({"sort": "bogus"}, Path("in.csv"), Path("out.kicad_sym"))
        assert "-s" not in args

    def test_value_flags_and_push(self):
        args = _build_args(
            {"type": "power_in", "style": "clock", "push": 0.5, "altDelimiter": "/"},
            Path("in.csv"),
            Path("out.kicad_sym"),
        )
        assert args[args.index("--type") : args.index("--type") + 2] == ["--type", "power_in"]
        assert args[args.index("--push") : args.index("--push") + 2] == ["--push", "0.5"]
        assert args[args.index("-a") : args.index("-a") + 2] == ["-a", "/"]

    def test_false_booleans_add_nothing(self):
        args = _build_args(
            {"merge": False, "overwrite": False}, Path("in.csv"), Path("out.kicad_sym")
        )
        assert args == ["-o", "out.kicad_sym", "in.csv"]


class TestValidation:
    def test_requires_output(self):
        r = create_symbol_from_csv({"csvText": EXAMPLE_CSV})
        assert r["success"] is False and "outputPath" in r["message"]

    def test_requires_exactly_one_input(self):
        r = create_symbol_from_csv({"outputPath": "x.kicad_sym"})
        assert r["success"] is False and "csvPath or csvText" in r["message"]

        r = create_symbol_from_csv(
            {"outputPath": "x.kicad_sym", "csvPath": "a.csv", "csvText": "b"}
        )
        assert r["success"] is False and "csvPath or csvText" in r["message"]

    def test_output_must_be_kicad_sym(self, tmp_path):
        r = create_symbol_from_csv({"csvText": EXAMPLE_CSV, "outputPath": str(tmp_path / "x.lib")})
        assert r["success"] is False and ".kicad_sym" in r["message"]

    def test_missing_csv_file(self, tmp_path):
        r = create_symbol_from_csv(
            {"csvPath": str(tmp_path / "nope.csv"), "outputPath": str(tmp_path / "x.kicad_sym")}
        )
        assert r["success"] is False and "not found" in r["message"]

    def test_missing_output_directory(self, tmp_path):
        r = create_symbol_from_csv(
            {"csvText": EXAMPLE_CSV, "outputPath": str(tmp_path / "no" / "such" / "x.kicad_sym")}
        )
        assert r["success"] is False and "directory" in r["message"].lower()


class TestMissingKiPart:
    def test_reports_missing_kipart(self, monkeypatch):
        monkeypatch.setattr(kipart_symbol, "_kipart_command", lambda: None)
        r = create_symbol_from_csv({"csvText": EXAMPLE_CSV, "outputPath": "/tmp/x.kicad_sym"})
        assert r["success"] is False
        assert r["message"] == kipart_missing_message()
        assert "pip install kipart" in r["message"]


class TestSubprocessHandling:
    def test_nonzero_exit_reports_stderr(self, tmp_path, monkeypatch):
        monkeypatch.setattr(kipart_symbol, "_kipart_command", lambda: ["kipart"])
        fake = MagicMock(returncode=2, stderr="bad pin data", stdout="")
        monkeypatch.setattr(kipart_symbol.subprocess, "run", lambda *a, **k: fake)

        r = create_symbol_from_csv(
            {"csvText": EXAMPLE_CSV, "outputPath": str(tmp_path / "out.kicad_sym")}
        )
        assert r["success"] is False
        assert "exit 2" in r["message"]
        assert r["errorDetails"] == "bad pin data"

    def test_success_reads_top_level_symbol_names(self, tmp_path, monkeypatch):
        out = tmp_path / "out.kicad_sym"
        monkeypatch.setattr(kipart_symbol, "_kipart_command", lambda: ["kipart"])

        def fake_run(argv, **kwargs):
            # Two parts; each writes its own _0_1/_1_1 unit shards, which must
            # not be counted as separate symbols.
            out.write_text(
                "(kicad_symbol_lib (version 20241209)\n"
                '  (symbol "PART_A"\n'
                '    (symbol "PART_A_0_1")\n'
                '    (symbol "PART_A_1_1")\n'
                "  )\n"
                '  (symbol "PART_B"\n'
                '    (symbol "PART_B_0_1")\n'
                "  )\n"
                ")\n",
                encoding="utf-8",
            )
            return MagicMock(returncode=0, stdout="ok", stderr="")

        monkeypatch.setattr(kipart_symbol.subprocess, "run", fake_run)
        r = create_symbol_from_csv({"csvText": EXAMPLE_CSV, "outputPath": str(out)})
        assert r["success"] is True
        assert r["symbolCount"] == 2
        assert r["symbols"] == ["PART_A", "PART_B"]

    def test_success_without_output_file_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(kipart_symbol, "_kipart_command", lambda: ["kipart"])
        monkeypatch.setattr(
            kipart_symbol.subprocess,
            "run",
            lambda *a, **k: MagicMock(returncode=0, stdout="", stderr=""),
        )
        r = create_symbol_from_csv(
            {"csvText": EXAMPLE_CSV, "outputPath": str(tmp_path / "missing.kicad_sym")}
        )
        assert r["success"] is False and "wrote no library" in r["message"]


@pytest.mark.skipif(not _HAS_KIPART, reason="kipart is not installed")
class TestRealKiPart:
    def test_builds_library_from_example_csv(self, tmp_path):
        out = tmp_path / "STM32F407VET6_Headers.kicad_sym"
        r = create_symbol_from_csv(
            {"csvText": EXAMPLE_CSV, "outputPath": str(out), "sort": "num", "ccw": True}
        )
        assert r["success"], r
        assert out.exists()
        assert r["symbolCount"] == 1
        assert r["symbols"] == ["STM32F407VET6_Board_Headers"]
        assert '(symbol "STM32F407VET6_Board_Headers"' in out.read_text(encoding="utf-8")

    def test_reads_csv_from_a_file(self, tmp_path):
        csv = tmp_path / "pins.csv"
        csv.write_text(EXAMPLE_CSV, encoding="utf-8")
        out = tmp_path / "FromFile.kicad_sym"
        r = create_symbol_from_csv({"csvPath": str(csv), "outputPath": str(out)})
        assert r["success"], r
        assert r["symbolCount"] == 1


@pytest.mark.skipif(not _HAS_KIPART, reason="kipart is not installed")
class TestRouting:
    def test_handle_command_runs_the_tool(self, tmp_path):
        """The command is registered and reachable through the real dispatcher."""
        with patch("kicad_interface.USE_IPC_BACKEND", False):
            from kicad_interface import KiCADInterface

            iface = KiCADInterface()
        assert "create_symbol_from_csv" in iface.command_routes

        out = tmp_path / "Routed.kicad_sym"
        r = iface.handle_command(
            "create_symbol_from_csv", {"csvText": EXAMPLE_CSV, "outputPath": str(out)}
        )
        assert r["success"], r
        assert out.exists()
        assert r["symbolCount"] == 1
