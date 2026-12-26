"""Schematic collision detection: symbols, pins, net labels and wires only.

This is deliberately narrower than ``check_schematic_legibility`` (which is
about what a *reader* trips over, text included). Here only electrically or
mechanically meaningful overlaps are reported:

  * symbol body vs. symbol body
  * symbol body vs. a net label -- a label snapped onto that symbol's own pin is
    its own connection, not a collision
  * net label vs. net label (including two global-label flags on one point)
  * pin vs. pin at the same sheet coordinate (two pins shorted)
  * wire / bus segments cutting across an unrelated symbol body

Reference, Value, Footprint and free schematic text are ignored entirely, so a
tidy but text-crowded sheet never trips it.

Adapted from the standalone ``kicad_collision_mcp.py`` prototype.
"""

from __future__ import annotations

import re
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.subprocess_flags import windows_no_console_flags


def _extract_blocks(src: str, head: str) -> List[str]:
    """Return every ``(head ...)`` top-level block, matching parens string-aware."""
    out: List[str] = []
    i, n = 0, len(src)
    token = f"({head}"
    while True:
        idx = src.find(token, i)
        if idx == -1:
            break
        # "(head" must be followed by whitespace, a paren or end -- not e.g. "(heading"
        nxt = idx + len(token)
        if nxt < n and src[nxt] not in " \t\r\n(":
            i = nxt
            continue
        depth, j = 0, idx
        closed = False
        while j < n:
            ch = src[j]
            if ch == '"':
                j += 1
                while j < n and src[j] != '"':
                    if src[j] == "\\":
                        j += 1
                    j += 1
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    out.append(src[idx : j + 1])
                    i = j + 1
                    closed = True
                    break
            j += 1
        if not closed:
            break
    return out


def _collect_geom(sym_block: str) -> Tuple[List[float], List[float], List[Tuple[float, float]]]:
    """Collect x's, y's and pin coordinates from a symbol/unit block (local frame)."""
    xs: List[float] = []
    ys: List[float] = []
    pins: List[Tuple[float, float]] = []
    for pm in re.finditer(r"\(pin\b.*?\(at\s+([\d.\-]+)\s+([\d.\-]+)", sym_block, re.S):
        px, py = float(pm.group(1)), float(pm.group(2))
        xs.append(px)
        ys.append(py)
        pins.append((px, py))
    for rm in re.finditer(
        r"\(rectangle\s+\(start\s+([\d.\-]+)\s+([\d.\-]+)\)\s+\(end\s+([\d.\-]+)\s+([\d.\-]+)\)",
        sym_block,
    ):
        xs.extend([float(rm.group(1)), float(rm.group(3))])
        ys.extend([float(rm.group(2)), float(rm.group(4))])
    for cm in re.finditer(
        r"\(circle\s+\(center\s+([\d.\-]+)\s+([\d.\-]+)\)\s+\(radius\s+([\d.\-]+)\)",
        sym_block,
    ):
        cx, cy, r = float(cm.group(1)), float(cm.group(2)), float(cm.group(3))
        xs.extend([cx - r, cx + r])
        ys.extend([cy - r, cy + r])
    for pl in _extract_blocks(sym_block, "polyline"):
        for xym in re.finditer(r"\(xy\s+([\d.\-]+)\s+([\d.\-]+)\)", pl):
            xs.append(float(xym.group(1)))
            ys.append(float(xym.group(2)))
    return xs, ys, pins


def _parse_lib_symbols(text: str) -> Dict[Tuple[str, int], Dict[str, Any]]:
    """Map ``(lib_id, unit)`` -> {"bbox": (x0,y0,x1,y1), "pins": [...]} in local coords."""
    lib_secs = _extract_blocks(text, "lib_symbols")
    if not lib_secs:
        return {}
    out: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for parent in _extract_blocks(lib_secs[0][len("(lib_symbols") :], "symbol"):
        m_name = re.match(r'\(symbol\s+"([^"]+)"', parent)
        if not m_name:
            continue
        lib_id = m_name.group(1)
        entry_short = lib_id.split(":", 1)[-1]
        sub_blocks = _extract_blocks(parent[len(m_name.group(0)) :], "symbol")

        unit_geoms: Dict[int, Tuple[List[float], List[float], List[Tuple[float, float]]]] = {}
        for sb in sub_blocks:
            sm = re.match(r'\(symbol\s+"([^"]+)"', sb)
            if not sm:
                continue
            um = re.match(rf"^{re.escape(entry_short)}_(\d+)_(\d+)$", sm.group(1))
            u_idx = int(um.group(1)) if um else 0
            xs, ys, pins = _collect_geom(sb)
            ux, uy, up = unit_geoms.setdefault(u_idx, ([], [], []))
            ux.extend(xs)
            uy.extend(ys)
            up.extend(pins)

        if not unit_geoms:
            xs, ys, pins = _collect_geom(parent)
            if xs and ys:
                out[(lib_id, 1)] = {"bbox": (min(xs), min(ys), max(xs), max(ys)), "pins": pins}
        else:
            cx_l, cy_l, cp_l = unit_geoms.get(0, ([], [], []))
            for u in [k for k in unit_geoms if k != 0] or [1]:
                ux, uy, up = unit_geoms.get(u, ([], [], []))
                ax, ay, ap = cx_l + ux, cy_l + uy, cp_l + up
                if ax and ay:
                    out[(lib_id, u)] = {
                        "bbox": (min(ax), min(ay), max(ax), max(ay)),
                        "pins": ap,
                    }
    return out


def _transform_pt(
    lx: float, ly: float, cx: float, cy: float, rot: int, mirror: Optional[str]
) -> Tuple[float, float]:
    """Symbol-local point -> sheet point (KiCad Y is down; library Y is up)."""
    x, y = lx, -ly
    if mirror == "x":
        y = -y
    elif mirror == "y":
        x = -x
    if rot == 90:
        x, y = y, -x
    elif rot == 180:
        x, y = -x, -y
    elif rot == 270:
        x, y = -y, x
    return (round(cx + x, 4), round(cy + y, 4))


def _transform_box(
    box: Tuple[float, float, float, float],
    cx: float,
    cy: float,
    rot: int,
    mirror: Optional[str],
) -> Tuple[float, float, float, float]:
    lx0, ly0, lx1, ly1 = box
    pts = [
        _transform_pt(lx0, ly0, cx, cy, rot, mirror),
        _transform_pt(lx1, ly0, cx, cy, rot, mirror),
        _transform_pt(lx0, ly1, cx, cy, rot, mirror),
        _transform_pt(lx1, ly1, cx, cy, rot, mirror),
    ]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _seg_intersects_box(
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    box: Tuple[float, float, float, float],
    tol: float = 0.05,
) -> bool:
    """True when an (orthogonal) wire segment passes through the box interior."""
    x0, y0, x1, y1 = box[0] + tol, box[1] + tol, box[2] - tol, box[3] - tol
    if x0 >= x1 or y0 >= y1:
        return False
    sx0, sx1 = min(p1[0], p2[0]), max(p1[0], p2[0])
    sy0, sy1 = min(p1[1], p2[1]), max(p1[1], p2[1])
    if sx1 <= x0 or sx0 >= x1 or sy1 <= y0 or sy0 >= y1:
        return False
    if abs(p1[0] - p2[0]) < 1e-4:  # vertical segment
        return x0 < p1[0] < x1 and not (sy1 <= y0 or sy0 >= y1)
    if abs(p1[1] - p2[1]) < 1e-4:  # horizontal segment
        return y0 < p1[1] < y1 and not (sx1 <= x0 or sx0 >= x1)
    return True


def detect_schematic_collisions(params: Dict[str, Any]) -> Dict[str, Any]:
    """Detect collisions among symbols, pins, net labels and wires/buses.

    Text (Reference / Value / Footprint / free text) is never considered.
    """
    sch_path = params.get("schematicPath") or params.get("schematic_path")
    if not sch_path:
        return {"success": False, "message": "schematicPath is required"}
    path = Path(sch_path)
    if not path.is_file():
        return {"success": False, "message": f"Schematic not found: {sch_path}"}

    padding_mm = float(params.get("padding_mm", params.get("paddingMm", 0.05)))
    check_wires = bool(params.get("check_wires", params.get("checkWires", True)))
    ignore_power_flags = bool(
        params.get("ignore_power_flags", params.get("ignorePowerFlags", True))
    )

    text = path.read_text(encoding="utf-8")
    lib_map = _parse_lib_symbols(text)
    items: List[Dict[str, Any]] = []
    all_pins: List[Tuple[str, Tuple[float, float]]] = []

    # 1. Symbols & pins (Reference/Value text is never read for collision).
    for blk in _extract_blocks(text, "symbol"):
        if "(lib_id " not in blk:
            continue
        m_id = re.search(r'\(lib_id\s+"([^"]+)"\)', blk)
        m_at = re.search(r"\(at\s+([\d.\-]+)\s+([\d.\-]+)(?:\s+(\d+))?\)", blk)
        m_unit = re.search(r"\(unit\s+(\d+)\)", blk)
        m_mirror = re.search(r"\(mirror\s+(x|y)\)", blk)
        m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        if not (m_id and m_at and m_ref):
            continue

        lib_id, ref = m_id.group(1), m_ref.group(1)
        if ignore_power_flags and ref.startswith("#"):
            continue

        cx, cy = float(m_at.group(1)), float(m_at.group(2))
        rot = int(m_at.group(3) or 0)
        unit = int(m_unit.group(1)) if m_unit else 1
        mirror = m_mirror.group(1) if m_mirror else None

        geom = lib_map.get((lib_id, unit)) or lib_map.get((lib_id, 1)) or {
            "bbox": (-2.54, -2.54, 2.54, 2.54),
            "pins": [],
        }
        bbox = _transform_box(geom["bbox"], cx, cy, rot, mirror)
        sheet_pins = {_transform_pt(px, py, cx, cy, rot, mirror) for px, py in geom["pins"]}
        for pt in sheet_pins:
            all_pins.append((f"PIN:{ref}", pt))

        items.append(
            {
                "id": f"SYM:{ref} ({lib_id})",
                "kind": "symbol",
                "at": (round(cx, 4), round(cy, 4)),
                "pins": sheet_pins,
                "bbox": [round(v, 3) for v in bbox],
            }
        )

    # 2. Net labels (label / global_label / hierarchical_label).
    lbl_pat = re.compile(
        r'\((global_label|hierarchical_label|label)\s+"([^"]+)"(.*?)\(at\s+([\d.\-]+)\s+([\d.\-]+)\s+(\d+)\)',
        re.S,
    )
    for m in lbl_pat.finditer(text):
        kind, name, _mid, xs, ys, rots = m.groups()
        x, y, rot = float(xs), float(ys), int(rots)
        has_flag = kind in ("global_label", "hierarchical_label")
        w = len(name) * 1.27 + (2.54 if has_flag else 0.5)
        h = 2.0
        if rot == 0:
            bbox = (x, y - h / 2, x + w, y + h / 2)
        elif rot == 180:
            bbox = (x - w, y - h / 2, x, y + h / 2)
        elif rot == 90:
            bbox = (x - h / 2, y - w, x + h / 2, y)
        else:
            bbox = (x - h / 2, y, x + h / 2, y + w)
        items.append(
            {
                "id": f"LBL:{name} @({x},{y})",
                "kind": kind,
                "at": (round(x, 4), round(y, 4)),
                "pins": set(),
                "bbox": [round(v, 3) for v in bbox],
            }
        )

    collisions: List[Dict[str, Any]] = []

    # 3. Symbol<->symbol, symbol<->label, label<->label.
    for a, b in combinations(items, 2):
        if a["kind"] == "symbol" and "label" in b["kind"] and b["at"] in a["pins"]:
            continue
        if b["kind"] == "symbol" and "label" in a["kind"] and a["at"] in b["pins"]:
            continue

        ax0, ay0, ax1, ay1 = a["bbox"]
        bx0, by0, bx1, by1 = b["bbox"]
        ox = min(ax1, bx1) - max(ax0, bx0) + padding_mm
        oy = min(ay1, by1) - max(ay0, by0) + padding_mm
        if ox > 0 and oy > 0:
            collisions.append(
                {
                    "type": f"{a['kind']}_vs_{b['kind']}",
                    "a": a["id"],
                    "b": b["id"],
                    "overlap_area_mm2": round(ox * oy, 3),
                    "a_bbox": a["bbox"],
                    "b_bbox": b["bbox"],
                }
            )

    # 4. Duplicate pin coordinates (two pins shorted at one point).
    seen_pins: Dict[Tuple[float, float], str] = {}
    for owner, pt in all_pins:
        if pt in seen_pins and seen_pins[pt] != owner:
            collisions.append(
                {
                    "type": "pin_vs_pin",
                    "a": seen_pins[pt],
                    "b": owner,
                    "overlap_area_mm2": 0.0,
                    "at": list(pt),
                }
            )
        seen_pins[pt] = owner

    # 5. Wire / bus segments crossing through unrelated symbol bodies.
    if check_wires:
        for wkind in ("wire", "bus"):
            for wb in _extract_blocks(text, wkind):
                pts = [
                    (float(m.group(1)), float(m.group(2)))
                    for m in re.finditer(r"\(xy\s+([\d.\-]+)\s+([\d.\-]+)\)", wb)
                ]
                if len(pts) < 2:
                    continue
                p1, p2 = pts[0], pts[1]
                for it in items:
                    if it["kind"] != "symbol":
                        continue
                    if p1 in it["pins"] or p2 in it["pins"]:
                        continue
                    if _seg_intersects_box(p1, p2, tuple(it["bbox"])):
                        collisions.append(
                            {
                                "type": f"{wkind}_vs_symbol",
                                "a": f"{wkind.upper()}:{p1}->{p2}",
                                "b": it["id"],
                                "overlap_area_mm2": 0.0,
                                "b_bbox": it["bbox"],
                            }
                        )

    collisions.sort(key=lambda c: c.get("overlap_area_mm2", 0.0), reverse=True)
    return {
        "success": True,
        "sch_path": str(path),
        "checked_items": len(items),
        "collision_count": len(collisions),
        "collisions": collisions,
        "message": f"{len(collisions)} collision(s)",
    }


def _find_kicad_cli() -> Optional[str]:
    """Locate kicad-cli on PATH or in the usual install locations."""
    import os
    import shutil

    found = shutil.which("kicad-cli")
    if found:
        return found
    for cand in (
        "/usr/bin/kicad-cli",
        "/usr/local/bin/kicad-cli",
        "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
    ):
        if os.path.isfile(cand):
            return cand
    return None


def run_schematic_erc(params: Dict[str, Any]) -> Dict[str, Any]:
    """Run ``kicad-cli sch erc --format json`` and return structured violations.

    ERC is the authoritative connectivity check (shorted nets via
    ``multiple_net_names``, ``pin_not_connected``, ``power_pin_not_driven`` …);
    a bounding-box scan cannot replace it. kicad-cli exits non-zero when
    violations exist, so only a missing/empty report counts as a failure.
    """
    import json as _json
    import subprocess
    import tempfile

    sch_path = params.get("schematicPath") or params.get("schematic_path")
    if not sch_path:
        return {"success": False, "message": "schematicPath is required"}
    path = Path(sch_path)
    if not path.is_file():
        return {"success": False, "message": f"Schematic not found: {sch_path}"}

    kicad_cli = params.get("kicadCli") or _find_kicad_cli()
    if not kicad_cli:
        return {
            "success": False,
            "message": "kicad-cli not found; install KiCad 8+ or pass kicadCli",
        }

    severity = str(params.get("severity", "all")).lower()
    sev_flag = {
        "all": "--severity-all",
        "error": "--severity-error",
        "errors": "--severity-error",
        "warning": "--severity-warning",
        "warnings": "--severity-warning",
    }.get(severity, "--severity-all")

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, newline=""
    ) as tmp:
        out = tmp.name
    try:
        cmd = [
            kicad_cli,
            "sch",
            "erc",
            "--format",
            "json",
            sev_flag,
            "--output",
            out,
            str(path),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=int(params.get("timeout", 180)),
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
        out_p = Path(out)
        if not out_p.exists() or out_p.stat().st_size == 0:
            return {
                "success": False,
                "message": "ERC produced no report",
                "errorDetails": proc.stderr,
            }
        data = _json.loads(out_p.read_text(encoding="utf-8"))
    finally:
        try:
            Path(out).unlink()
        except OSError:
            pass

    raw: List[Dict[str, Any]] = list(data.get("violations", []))
    for sheet in data.get("sheets", []):
        raw.extend(sheet.get("violations", []))

    violations: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {"error": 0, "warning": 0, "info": 0, "exclusion": 0}
    by_type: Dict[str, int] = {}
    for v in raw:
        sev = v.get("severity", "error")
        counts[sev] = counts.get(sev, 0) + 1
        vtype = v.get("type", "unknown")
        by_type[vtype] = by_type.get(vtype, 0) + 1
        items = v.get("items", [])
        loc: Dict[str, Any] = {}
        if items and isinstance(items[0], dict) and "pos" in items[0]:
            loc = {"x": items[0]["pos"].get("x"), "y": items[0]["pos"].get("y")}
        violations.append(
            {
                "type": vtype,
                "severity": sev,
                "message": v.get("description", ""),
                "location": loc,
            }
        )

    return {
        "success": True,
        "sch_path": str(path),
        "violation_count": len(violations),
        "severity_counts": counts,
        "type_counts": by_type,
        "violations": violations,
        "message": f"{len(violations)} ERC violation(s)",
    }
