"""Unified, design-wide query instrument (``query_design``).

One tool answers every "list me ..." question with the same batch options, all
backed by :mod:`commands.batch_query`:

    scope       pcb_components | pcb_pads | pcb_nets |
                sch_components | sch_nets | sch_labels |
                erc | drc | erc_drc
    filter      referencePrefix / referencePattern / libId / value / footprint
    select      field projection ("only coords", "only references", ...)
    sortBy      field name (position sorts by x, then y)
    descending  reverse the order
    uniqueBy    "make unique by some key": a field, a list of fields, or true
    unique      shorthand for the scope's natural key
    limit       slice
    countOnly   return only the count

Each scope has a domain-aware default key (components by reference, pads by
reference+number+position so multi-layer duplicates collapse, nets by name,
violations by type+severity+description) and its own field list, so an invalid
``sortBy``/``select``/``uniqueBy`` always returns a clear validation error.

PCB scopes read the loaded board (SWIG or live IPC); schematic scopes reuse the
existing schematic handlers; ``erc``/``drc`` shell out to ``kicad-cli`` and group
duplicate violations with occurrence counts.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import subprocess
import tempfile
from typing import Any, Dict, List, Optional

from commands.batch_query import apply_query, unique_rows
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

# scope -> (row-list key, field list, natural unique key)
_SCOPES: Dict[str, Dict[str, Any]] = {
    "pcb_components": {
        "fields": ["reference", "value", "footprint", "position", "rotation", "layer"],
        "unique": ["reference"],
    },
    "pcb_pads": {
        "fields": [
            "reference",
            "name",
            "number",
            "position",
            "net",
            "netCode",
            "layers",
            "size",
            "drillSize",
            "bbox",
        ],
        "unique": ["reference", "number", "position"],
    },
    "pcb_nets": {
        "fields": ["name", "code", "padCount", "trackCount", "viaCount", "lengthMm"],
        "unique": ["name"],
    },
    "sch_components": {
        "fields": [
            "reference",
            "libId",
            "value",
            "footprint",
            "position",
            "rotation",
            "uuid",
            "onBoard",
            "inBom",
            "pins",
            "properties",
        ],
        "unique": ["reference"],
    },
    "sch_nets": {"fields": ["name", "connections", "pinCount"], "unique": ["name"]},
    "sch_labels": {
        "fields": ["netName", "labelType", "position", "rotation"],
        "unique": ["netName", "labelType", "position"],
    },
    "erc": {"fields": ["type", "severity", "description", "position"], "unique": None},
    "drc": {"fields": ["type", "severity", "description", "position"], "unique": None},
}


class QueryDesignCommands:
    """Design-wide read instrument; needs the interface for schematic + board."""

    def __init__(self, board: Any = None, interface: Any = None) -> None:
        self.board = board
        self.interface = interface

    # -- helpers ------------------------------------------------------------ #

    def _board(self) -> Any:
        board = self.board or getattr(self.interface, "board", None)
        return board

    def _error(self, message: str, details: str = "") -> Dict[str, Any]:
        return {"success": False, "message": message, "errorDetails": details or message}

    # -- PCB scopes --------------------------------------------------------- #

    def _pcb_component_rows(self, board: Any = None) -> List[Dict[str, Any]]:
        board = board or self._board()
        rows: List[Dict[str, Any]] = []
        for fp in board.GetFootprints():
            pos = fp.GetPosition()
            rows.append(
                {
                    "reference": fp.GetReference(),
                    "value": fp.GetValue(),
                    "footprint": fp.GetFPIDAsString(),
                    "position": {"x": pos.x / 1e6, "y": pos.y / 1e6, "unit": "mm"},
                    "rotation": fp.GetOrientation().AsDegrees(),
                    "layer": board.GetLayerName(fp.GetLayer()),
                }
            )
        return rows

    def _pcb_pad_rows(self, refs: Optional[List[str]]) -> List[Dict[str, Any]]:
        board = self._board()
        patterns = [str(r) for r in refs] if refs else None
        component_commands = getattr(self.interface, "component_commands", None)
        rows: List[Dict[str, Any]] = []
        for fp in board.GetFootprints():
            ref = fp.GetReference()
            if patterns and not any(fnmatch.fnmatchcase(ref, p) for p in patterns):
                continue
            if component_commands is not None:
                rows.extend(component_commands._pads_for_footprint(fp))
            else:  # pragma: no cover - only when called without an interface
                for pad in fp.Pads():
                    pos = pad.GetPosition()
                    rows.append(
                        {
                            "reference": ref,
                            "name": pad.GetName(),
                            "number": pad.GetNumber(),
                            "position": {"x": pos.x / 1e6, "y": pos.y / 1e6, "unit": "mm"},
                            "net": pad.GetNetname(),
                            "netCode": pad.GetNetCode(),
                        }
                    )
        return rows

    def _pcb_net_rows(self, board: Any = None) -> List[Dict[str, Any]]:
        import pcbnew

        board = board or self._board()
        nets: Dict[str, Dict[str, Any]] = {}
        try:
            for name, item in board.GetNetsByName().items():
                key = str(name)
                nets[key] = {
                    "name": key,
                    "code": item.GetNetCode() if hasattr(item, "GetNetCode") else None,
                    "padCount": 0,
                    "trackCount": 0,
                    "viaCount": 0,
                    "lengthMm": 0.0,
                }
        except Exception as e:  # noqa: BLE001 - best effort
            logger.debug(f"pcb_nets: GetNetsByName failed: {e}")
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                nm = pad.GetNetname()
                if nm in nets:
                    nets[nm]["padCount"] += 1
        for track in board.GetTracks():
            nm = track.GetNetname()
            if nm not in nets:
                continue
            if isinstance(track, pcbnew.PCB_VIA):
                nets[nm]["viaCount"] += 1
            else:
                nets[nm]["trackCount"] += 1
                try:
                    nets[nm]["lengthMm"] += track.GetLength() / 1e6
                except Exception:  # noqa: BLE001 - arc/other shapes
                    pass
        return list(nets.values())

    # -- schematic scopes (delegate to the interface handlers) -------------- #

    def _delegate(self, handler_name: str, params: Dict[str, Any], key: str) -> Optional[List[Dict[str, Any]]]:
        handler = getattr(self.interface, handler_name, None)
        if not callable(handler):
            return None
        result = handler(params)
        if not isinstance(result, dict) or not result.get("success"):
            return None
        rows = result.get(key)
        return rows if isinstance(rows, list) else []

    # -- ERC / DRC via kicad-cli -------------------------------------------- #

    @staticmethod
    def _run_cli(args: List[str]) -> Optional[Dict[str, Any]]:
        try:
            proc = subprocess.run(
                ["kicad-cli", *args],
                capture_output=True,
                text=True,
                check=False,
                stdin=subprocess.DEVNULL,
                creationflags=windows_no_console_flags(),
            )
        except (OSError, ValueError) as e:
            logger.debug(f"kicad-cli failed: {e}")
            return None
        out = proc.stdout
        start = out.find("{")
        if start < 0:
            return None
        try:
            return json.loads(out[start:])
        except ValueError:
            return None

    @staticmethod
    def _collect_violations(node: Any, out: List[Dict[str, Any]]) -> None:
        if isinstance(node, dict):
            if "severity" in node and ("type" in node or "description" in node):
                out.append(
                    {
                        "type": str(node.get("type", "")),
                        "severity": str(node.get("severity", "")),
                        "description": str(node.get("description", "")),
                        "position": node.get("position") or node.get("pos"),
                    }
                )
            for value in node.values():
                QueryDesignCommands._collect_violations(value, out)
        elif isinstance(node, list):
            for item in node:
                QueryDesignCommands._collect_violations(item, out)

    def _violation_rows(self, kind: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        path = params.get("schematicPath") if kind == "erc" else params.get("boardPath")
        if not path:
            # fall back to the active project's root document
            try:
                from kicad_api import process_probe

                docs = process_probe.detect_open_documents()
                path = docs.get("rootSchematic") if kind == "erc" else docs.get("openBoard")
            except Exception:  # noqa: BLE001
                path = None
        if not path:
            return []
        fd, tmp = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            if kind == "erc":
                report = self._run_cli(["sch", "erc", "--format", "json", "-o", tmp, str(path)])
            else:
                report = self._run_cli(["pcb", "drc", "--format", "json", "-o", tmp, str(path)])
            if report is None:
                try:
                    with open(tmp, "r", encoding="utf-8") as handle:
                        report = json.load(handle)
                except (OSError, ValueError):
                    return []
            rows: List[Dict[str, Any]] = []
            self._collect_violations(report, rows)
            return rows
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # -- entry point -------------------------------------------------------- #

    def query_design(self, params: Dict[str, Any]) -> Dict[str, Any]:
        scope = params.get("scope") or params.get("target")
        if not scope:
            return self._error(
                "Missing scope",
                f"scope is required; one of {sorted(_SCOPES)}",
            )
        if scope not in _SCOPES:
            return self._error(
                f"Unknown scope '{scope}'", f"valid scopes: {sorted(_SCOPES)}"
            )
        spec = _SCOPES[scope]
        fields = spec["fields"]
        default_unique = spec["unique"]

        # --- gather raw rows per scope ----------------------------------- #
        if scope == "pcb_components":
            rows = self._pcb_component_rows()
        elif scope == "pcb_pads":
            rows = self._pcb_pad_rows(params.get("refs"))
        elif scope == "pcb_nets":
            rows = self._pcb_net_rows()
        elif scope == "sch_components":
            rows = self._delegate(
                "_handle_list_schematic_components", params, "components"
            )
            if rows is None:
                return self._error("schematic components unavailable", "pass schematicPath")
        elif scope == "sch_nets":
            rows = self._delegate("_handle_list_schematic_nets", params, "nets")
            if rows is None:
                return self._error("schematic nets unavailable", "pass schematicPath")
        elif scope == "sch_labels":
            rows = self._delegate("_handle_list_schematic_labels", params, "labels")
            if rows is None:
                return self._error("schematic labels unavailable", "pass schematicPath")
        elif scope == "erc":
            rows = self._violation_rows("erc", params)
        elif scope == "drc":
            rows = self._violation_rows("drc", params)
        else:  # erc_drc
            rows = self._violation_rows("erc", params) + self._violation_rows("drc", params)

        # --- shared batch pipeline --------------------------------------- #
        if scope in ("erc", "drc"):
            default_unique = ["type", "severity", "description"]
        query, error = apply_query(rows, params, all_fields=fields, default_unique=default_unique)
        if error:
            return error
        if query["countOnly"]:
            return {"success": True, "scope": scope, "count": query["total"], "total": query["total"]}

        out_rows = query["rows"]
        # Aggregate duplicate violations with occurrence counts.
        if scope in ("erc", "drc", "erc_drc"):
            counts: Dict[str, int] = {}
            for row in out_rows:
                key = json.dumps(
                    [row.get("type"), row.get("severity"), row.get("description")],
                    sort_keys=True,
                )
                counts[key] = counts.get(key, 0) + 1
            for row in out_rows:
                key = json.dumps(
                    [row.get("type"), row.get("severity"), row.get("description")],
                    sort_keys=True,
                )
                row["count"] = counts[key]

        return {
            "success": True,
            "scope": scope,
            "rows": out_rows,
            "count": query["count"],
            "total": query["total"],
        }

    # -- Phase 3: parity + audit ------------------------------------------- #

    def _sch_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Schematic handler params, resolving the root sheet via the OS probe."""
        out = dict(params)
        if not out.get("schematicPath"):
            try:
                from kicad_api import process_probe

                out["schematicPath"] = process_probe.detect_open_documents().get("rootSchematic")
            except Exception:  # noqa: BLE001
                pass
        return out

    def check_design_parity(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Diff the schematic against the board: unplaced, extra, value, nets.

        Both sides are deduplicated first (components by reference, nets by name),
        and virtual symbols — power/flag references (#PWR/#FLG) and any symbol
        whose "Exclude from board" is set (on_board no) — are ignored, so the
        report shows only real mismatches.
        """
        sch_params = self._sch_params(params)
        sch_rows = self._delegate("_handle_list_schematic_components", sch_params, "components")
        if sch_rows is None:
            return self._error(
                "schematic unavailable for parity check",
                "pass schematicPath or open the project in KiCad",
            )
        sch: Dict[str, Dict[str, Any]] = {}
        for row in unique_rows(sch_rows, ["reference"]):
            ref = str(row.get("reference", ""))
            # Skip virtual symbols: power/flag references (#PWR/#FLG) and any
            # symbol whose "Exclude from board" is set (on_board no). Neither
            # has a footprint on the PCB, so counting one would report a phantom
            # "missing footprint" for every ground symbol.
            if ref and not ref.startswith("#") and row.get("onBoard", True):
                sch[ref] = row
        board = self._board()
        board_path = params.get("boardPath")
        if board_path:
            try:
                import pcbnew

                board = pcbnew.LoadBoard(str(board_path))
            except Exception as e:  # noqa: BLE001
                logger.debug(f"parity: could not load boardPath {board_path!r}: {e}")
        pcb: Dict[str, Dict[str, Any]] = {}
        for row in unique_rows(self._pcb_component_rows(board), ["reference"]):
            pcb[str(row.get("reference", ""))] = row

        unplaced = sorted(set(sch) - set(pcb))
        extra = sorted(set(pcb) - set(sch))
        value_mismatches = []
        for ref in sorted(set(sch) & set(pcb)):
            sv = str(sch[ref].get("value", "") or "")
            pv = str(pcb[ref].get("value", "") or "")
            if sv and pv and sv != pv:
                value_mismatches.append({"reference": ref, "schematic": sv, "pcb": pv})

        sch_nets = self._delegate("_handle_list_schematic_nets", sch_params, "nets") or []
        sch_net_names = {
            str(n.get("name", "")) for n in sch_nets if n.get("name")
        }
        pcb_net_names = {str(r.get("name", "")) for r in self._pcb_net_rows(board)}
        missing_nets = sorted(n for n in sch_net_names if n and n not in pcb_net_names)

        return {
            "success": True,
            "schematicPath": sch_params.get("schematicPath"),
            "unplacedFootprints": unplaced,
            "extraFootprints": extra,
            "valueMismatches": value_mismatches,
            "missingNets": missing_nets,
            "counts": {
                "unplaced": len(unplaced),
                "extra": len(extra),
                "valueMismatches": len(value_mismatches),
                "missingNets": len(missing_nets),
            },
        }

    def run_design_audit(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """One pre-routing/pre-release health check: ERC + DRC + parity diff."""
        sch_params = self._sch_params(params)
        erc = self.query_design({"scope": "erc", **sch_params})
        drc = self.query_design({"scope": "drc", **{k: v for k, v in params.items() if k != "schematicPath"}})
        parity = self.check_design_parity(params)
        summary = {
            "ercViolations": erc.get("total", 0) if isinstance(erc, dict) else 0,
            "drcViolations": drc.get("total", 0) if isinstance(drc, dict) else 0,
            "unplacedFootprints": parity.get("counts", {}).get("unplaced", 0),
            "valueMismatches": parity.get("counts", {}).get("valueMismatches", 0),
            "missingNets": parity.get("counts", {}).get("missingNets", 0),
        }
        summary["ok"] = not any(
            (
                summary["ercViolations"],
                summary["drcViolations"],
                summary["unplacedFootprints"],
                summary["valueMismatches"],
                summary["missingNets"],
            )
        )
        return {"success": True, "summary": summary, "erc": erc, "drc": drc, "parity": parity}


__all__ = ["QueryDesignCommands"]
