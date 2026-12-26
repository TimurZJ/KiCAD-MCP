"""Footprint creation grew arbitrary geometry and a batch entry point.

``create_footprint`` keeps its handful of simple arguments (pads, courtyard,
silkscreen, fabLayer, …) but now also takes a ``features`` list of raw
primitives (line / rect / circle / arc / poly / text / pad) for shapes the
rectangle shortcuts cannot express — an RF connector's chamfered body, its
ground wings, its coax circles. ``batch_create_footprints`` drives the same
builder for one or many footprints in a single call.
"""

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands.footprint import FootprintCreator  # noqa: E402


def _balanced(text: str) -> bool:
    depth = 0
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


_FEATURES = [
    {"type": "line", "start": [-1.3, -0.9], "end": [-1.5, -0.9], "layer": "F.Fab", "width": 0.08},
    {"type": "rect", "start": [-2.25, -2.5], "end": [2.25, 1.7], "layer": "F.CrtYd", "width": 0.05},
    {"type": "circle", "center": [0, 0], "end": [1, 0], "layer": "F.Fab", "width": 0.1},
    {"type": "arc", "start": [-1, 0], "mid": [0, 1], "end": [1, 0], "layer": "F.Fab", "width": 0.1},
    {
        "type": "poly",
        "pts": [[-1.3, -1.3], [0.8, -1.3], [1.3, -0.8], [1.3, 1.3], [-1.3, 1.3]],
        "layer": "F.Fab",
        "width": 0.1,
    },
    {"type": "text", "text": "${REFERENCE}", "at": [0, 0], "layer": "F.Fab", "size": 0.5, "thickness": 0.08},
    {"type": "smd", "number": "3", "shape": "rect", "at": {"x": 0, "y": 0}, "size": {"w": 1, "h": 1}},
]


@pytest.mark.unit
class TestFeatureSerializer:
    def test_every_primitive_is_emitted(self, tmp_path: Any) -> None:
        lib = tmp_path / "Lib.pretty"
        r = FootprintCreator().create_footprint(
            library_path=str(lib), name="Complex", features=_FEATURES
        )
        assert r["success"], r
        text = Path(r["path"]).read_text(encoding="utf-8")
        assert "(fp_line" in text
        assert "(fp_rect" in text
        assert "(fp_circle" in text
        assert "(fp_arc" in text
        assert "(fp_poly" in text
        assert "(fp_text user" in text
        assert '(pad "3" smd rect' in text
        assert '(layer "F.CrtYd")' in text
        assert _balanced(text)

    def test_explicit_pad_feature_form(self, tmp_path: Any) -> None:
        """A pad may also be spelled {"type": "pad", "padType": "smd", ...}."""
        lib = tmp_path / "Lib.pretty"
        r = FootprintCreator().create_footprint(
            library_path=str(lib),
            name="PadForm",
            features=[
                {
                    "type": "pad",
                    "padType": "thru_hole",
                    "number": "1",
                    "shape": "circle",
                    "at": {"x": 0, "y": 0},
                    "size": {"w": 1.6, "h": 1.6},
                    "drill": 0.8,
                }
            ],
        )
        text = Path(r["path"]).read_text(encoding="utf-8")
        assert '(pad "1" thru_hole circle' in text
        assert "(drill 0.8)" in text

    def test_points_accept_both_shapes(self, tmp_path: Any) -> None:
        lib = tmp_path / "Lib.pretty"
        r = FootprintCreator().create_footprint(
            library_path=str(lib),
            name="Points",
            features=[{"type": "line", "start": {"x": 1, "y": 2}, "end": [3, 4], "layer": "F.Fab"}],
        )
        text = Path(r["path"]).read_text(encoding="utf-8")
        assert "(start 1 2)" in text
        assert "(end 3 4)" in text

    def test_attr_and_value_text(self, tmp_path: Any) -> None:
        lib = tmp_path / "Lib.pretty"
        r = FootprintCreator().create_footprint(
            library_path=str(lib),
            name="WithAttr",
            attr="smd exclude_from_pos_files",
            value_text="U.FL",
        )
        text = Path(r["path"]).read_text(encoding="utf-8")
        assert "(attr smd exclude_from_pos_files)" in text
        assert '(property "Value" "U.FL"' in text

    def test_unknown_feature_type_raises(self, tmp_path: Any) -> None:
        with pytest.raises(ValueError):
            FootprintCreator().create_footprint(
                library_path=str(tmp_path / "Lib.pretty"),
                name="Bad",
                features=[{"type": "hexagon"}],
            )


@pytest.mark.unit
class TestBatch:
    def test_creates_multiple(self, tmp_path: Any) -> None:
        lib = tmp_path / "Lib.pretty"
        r = FootprintCreator().create_footprints(
            [
                {"name": "A", "pads": [{"number": "1", "type": "smd", "at": {"x": 0, "y": 0}, "size": {"w": 1, "h": 1}}]},
                {"name": "B", "features": _FEATURES},
            ],
            library_path=str(lib),
        )
        assert r["success"], r
        assert r["created_count"] == 2
        assert r["error_count"] == 0
        assert (lib / "A.kicad_mod").exists()
        assert (lib / "B.kicad_mod").exists()

    def test_bad_spec_does_not_abort_the_batch(self, tmp_path: Any) -> None:
        lib = tmp_path / "Lib.pretty"
        r = FootprintCreator().create_footprints(
            [
                {"name": "Good"},
                {"name": "Bad", "features": [{"type": "nope"}]},
                {"name": ""},  # missing name
            ],
            library_path=str(lib),
        )
        assert r["created_count"] == 1
        assert r["error_count"] == 2
        assert r["success"] is False
        assert (lib / "Good.kicad_mod").exists()
        assert not (lib / "Bad.kicad_mod").exists()

    def test_missing_library_path_is_an_error(self, tmp_path: Any) -> None:
        r = FootprintCreator().create_footprints([{"name": "X"}])
        assert r["success"] is False
        assert r["error_count"] == 1


@pytest.mark.unit
class TestHandler:
    def _call(self, params: dict) -> dict:
        from kicad_interface import KiCADInterface

        return KiCADInterface()._handle_batch_create_footprints(params)

    def test_route_registered(self) -> None:
        from kicad_interface import KiCADInterface

        assert "batch_create_footprints" in KiCADInterface().command_routes

    def test_batch_handler(self, tmp_path: Any) -> None:
        lib = tmp_path / "Lib.pretty"
        result = self._call(
            {
                "libraryPath": str(lib),
                "footprints": [
                    {"name": "H1", "features": _FEATURES},
                    {"name": "H2", "pads": []},
                ],
            }
        )
        assert result["success"], result
        assert result["created_count"] == 2

    def test_single_footprint_backward_compat(self, tmp_path: Any) -> None:
        """A bare name + simple fields is accepted as a one-footprint call."""
        lib = tmp_path / "Lib.pretty"
        result = self._call(
            {
                "libraryPath": str(lib),
                "name": "Solo",
                "pads": [{"number": "1", "type": "smd", "at": {"x": 0, "y": 0}, "size": {"w": 1, "h": 1}}],
            }
        )
        assert result["success"], result
        assert result["created_count"] == 1
        assert (lib / "Solo.kicad_mod").exists()

    def test_missing_footprints_errors(self) -> None:
        result = self._call({})
        assert result["success"] is False


@pytest.mark.unit
class TestSchemaSurface:
    def _tools(self) -> dict:
        path = Path(__file__).parent.parent / "python" / "schemas" / "tool_schemas_mcp.json"
        return {t["name"]: t for t in json.loads(path.read_text(encoding="utf-8"))}

    def test_batch_tool_declared(self) -> None:
        tools = self._tools()
        assert "batch_create_footprints" in tools
        schema = tools["batch_create_footprints"]["inputSchema"]
        assert schema["required"] == ["footprints"]
        item = schema["properties"]["footprints"]["items"]
        assert item["required"] == ["name"]
        assert "features" in item["properties"]

    def test_create_footprint_gained_features(self) -> None:
        props = self._tools()["create_footprint"]["inputSchema"]["properties"]
        assert "features" in props
        assert "attr" in props
