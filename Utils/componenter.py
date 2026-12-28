"""KiCad PCB -> Footprint Exploder / Converter.

Reads a `(kicad_pcb ...)` fragment from the clipboard (as produced by
Ctrl+C in the PCB editor), explodes every nested `(footprint ...)` block into
atomic primitives in board-absolute coordinates, tags each primitive with its
source / domain / layer / primitive type, and lets the user filter, mirror and
re-emit a clean KiCad 10 footprint S-expression ready to paste (Ctrl+V) into the
Footprint Editor.

Pipeline order (see the two-stage architecture):
  1. Explode nested footprints (apply each component's (at X Y ROT); B.Cu
     children are already stored in the mirrored local frame, so no extra
     Y negation is applied -- only the placement rotation).
  2. Filter by Source, Copper Layer/Primitives and Non-Copper Layer/Primitives.
  3. Transform filtered items: Mirror X / Mirror Y (+ optional F.* <-> B.* flip),
     then Center Origin (0,0) if requested.
  4. Render the live 2D preview (rotated roundrect / oval / rect / circle pads)
     and emit the KiCad 10.0 S-expression output.
"""

import math
import re
import shutil
import subprocess
import tkinter as tk
from tkinter import messagebox, ttk
import uuid


# --- Clipboard Helpers (X11 & Wayland) ---

def get_clipboard() -> str:
    if shutil.which("wl-paste"):
        for mime in ("text/x-kicad-pcb", "text/plain;charset=utf-8", "TEXT"):
            res = subprocess.run(
                ["wl-paste", "--no-newline", "--type", mime],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0 and "(kicad_pcb" in res.stdout:
                return res.stdout

    if shutil.which("xclip"):
        targets_res = subprocess.run(
            ["xclip", "-o", "-selection", "clipboard", "-t", "TARGETS"],
            capture_output=True,
            text=True,
        )
        targets = targets_res.stdout.splitlines() if targets_res.returncode == 0 else []
        for target in ("text/x-kicad-pcb", "UTF8_STRING", "text/plain;charset=utf-8", "TEXT"):
            if not targets or target in targets:
                res = subprocess.run(
                    ["xclip", "-o", "-selection", "clipboard", "-t", target],
                    capture_output=True,
                    text=True,
                )
                if res.returncode == 0 and "(kicad_pcb" in res.stdout:
                    return res.stdout

    raise RuntimeError(
        "No valid '(kicad_pcb' data found in clipboard.\n"
        "Copy items in KiCad PCB Editor first (ensure 'xclip' or 'wl-clipboard' is installed)."
    )


def set_clipboard(text: str) -> None:
    if shutil.which("wl-copy"):
        subprocess.run(["wl-copy", "--type", "text/plain;charset=utf-8"], input=text, text=True, check=True)
        return

    if shutil.which("xclip"):
        subprocess.run(
            ["xclip", "-i", "-selection", "clipboard", "-t", "UTF8_STRING"],
            input=text,
            text=True,
            check=True,
        )
        return

    raise RuntimeError("Neither 'wl-copy' nor 'xclip' is installed.")


# --- S-Expression Parsing Helpers ---

def extract_balanced_blocks(text: str, keyword: str, start_pos: int = 0) -> list[tuple[int, int, str]]:
    """Return list of (start_idx, end_idx, block_str) for balanced `(keyword ...)` blocks."""
    blocks: list[tuple[int, int, str]] = []
    pattern = re.compile(rf"\(\s*{re.escape(keyword)}\b")
    pos = start_pos
    while True:
        match = pattern.search(text, pos)
        if not match:
            break
        start = match.start()
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
                if depth == 0:
                    blocks.append((start, i + 1, text[start : i + 1]))
                    pos = i + 1
                    break
        else:
            break
    return blocks


def strip_child_blocks(block: str, keywords: list[str]) -> str:
    """Remove named child S-expression blocks from a parent block (metadata stripping)."""
    out = block
    for kw in keywords:
        while True:
            matches = extract_balanced_blocks(out, kw, 1)
            if not matches:
                break
            s, e, _ = matches[0]
            out = out[:s].rstrip() + out[e:]
    return out


def parse_at(block: str) -> tuple[float, float, float]:
    m = re.search(r"\(at\s+([0-9.\-]+)\s+([0-9.\-]+)(?:\s+([0-9.\-]+))?\)", block)
    if m:
        return float(m.group(1)), float(m.group(2)), float(m.group(3) or 0.0)
    return 0.0, 0.0, 0.0


def parse_xy(block: str, tag: str) -> tuple[float, float] | None:
    m = re.search(rf"\({tag}\s+([0-9.\-]+)\s+([0-9.\-]+)\)", block)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


def norm_angle(deg: float) -> float:
    # Normalize to (-180, 180]; 360 collapses to 0 so emitted angles stay clean.
    deg = deg % 360.0
    if deg > 180.0:
        deg -= 360.0
    if abs(deg) < 1e-6:
        return 0.0
    return round(deg, 6)


def rotate_point(x: float, y: float, angle_deg: float) -> tuple[float, float]:
    """KiCad screen space: +X right, +Y down, +angle CCW.

    x' = x*cos + y*sin ; y' = -x*sin + y*cos
    """
    if abs(angle_deg) < 1e-9:
        return x, y
    rad = math.radians(angle_deg)
    c, s = math.cos(rad), math.sin(rad)
    return x * c + y * s, -x * s + y * c


def transform_sexpr_coords(block: str, fn_pt, fn_angle=None) -> str:
    """Apply fn_pt(x, y) to every (at|start|end|center|mid|xy X Y [ANG]) tag in block."""
    def repl(match: re.Match) -> str:
        tag = match.group(1)
        x = float(match.group(2))
        y = float(match.group(3))
        ang_str = match.group(4)
        nx, ny = fn_pt(x, y)
        if ang_str is not None and ang_str.strip() != "":
            ang = float(ang_str.strip())
            if fn_angle:
                ang = fn_angle(ang)
            return f"({tag} {nx:.6g} {ny:.6g} {norm_angle(ang):.6g})"
        return f"({tag} {nx:.6g} {ny:.6g})"

    return re.sub(
        r"\((at|start|end|center|mid|xy)\s+([0-9.\-]+)\s+([0-9.\-]+)(\s+[0-9.\-]+)?\)",
        repl,
        block,
    )


def rect_to_poly_if_rotated(block: str, fp_x: float, fp_y: float, fp_rot: float) -> str:
    """Transform fp_rect corners to world coords; convert to fp_poly if rotated by non-90 deg."""
    s = parse_xy(block, "start")
    e = parse_xy(block, "end")
    if not s or not e:
        return transform_sexpr_coords(
            block,
            lambda x, y: (fp_x + rotate_point(x, y, fp_rot)[0], fp_y + rotate_point(x, y, fp_rot)[1]),
        )

    corners = [(s[0], s[1]), (e[0], s[1]), (e[0], e[1]), (s[0], e[1])]
    w_corners = []
    for cx, cy in corners:
        rx, ry = rotate_point(cx, cy, fp_rot)
        w_corners.append((fp_x + rx, fp_y + ry))

    # Orthogonal rotation keeps an axis-aligned rectangle
    if abs(fp_rot % 90.0) < 1e-5:
        xs = [p[0] for p in w_corners]
        ys = [p[1] for p in w_corners]
        out = re.sub(r"\(start\s+[^\)]+\)", f"(start {min(xs):.6g} {min(ys):.6g})", block)
        out = re.sub(r"\(end\s+[^\)]+\)", f"(end {max(xs):.6g} {max(ys):.6g})", out)
        return out

    # Arbitrary angle -> convert fp_rect to fp_poly
    pts_str = " ".join(f"(xy {px:.6g} {py:.6g})" for px, py in w_corners)
    stroke_m = extract_balanced_blocks(block, "stroke")
    fill_m = re.search(r"\(fill\s+([^\)]+)\)", block)
    layer_m = re.search(r'\(layer\s+"([^"]+)"\)', block)
    stroke_txt = stroke_m[0][2] if stroke_m else "(stroke (width 0.1) (type default))"
    fill_txt = f"(fill {fill_m.group(1)})" if fill_m else "(fill no)"
    layer_txt = f'(layer "{layer_m.group(1)}")' if layer_m else '(layer "F.SilkS")'
    return (
        f"(fp_poly\n\t(pts {pts_str})\n\t{stroke_txt}\n\t{fill_txt}\n\t{layer_txt}\n"
        f'\t(uuid "{uuid.uuid4()}")\n)'
    )


# --- Atomic Item Extraction & Component Exploder ---

def parse_pcb_clipboard(pcb_text: str) -> list[dict]:
    if "(kicad_pcb" not in pcb_text:
        raise ValueError("Clipboard does not contain '(kicad_pcb' data.")

    items: list[dict] = []

    # 1. Extract nested (footprint ...) blocks first, then blank them out of the top level.
    fp_blocks = extract_balanced_blocks(pcb_text, "footprint")
    top_level_text = pcb_text
    for s_idx, e_idx, _ in reversed(fp_blocks):
        top_level_text = top_level_text[:s_idx] + top_level_text[e_idx:]

    for _, _, fp_block in fp_blocks:
        fp_x, fp_y, fp_rot = parse_at(fp_block)
        ref_m = re.search(r'\(property\s+"Reference"\s+"([^"]*)"', fp_block)
        fp_ref = ref_m.group(1) if ref_m else "REF"

        def to_world(lx: float, ly: float, x0=fp_x, y0=fp_y, rot=fp_rot) -> tuple[float, float]:
            # B.Cu children are already stored in the mirrored local frame: apply rotation only.
            rx, ry = rotate_point(lx, ly, rot)
            return x0 + rx, y0 + ry

        # 1a. Component graphical primitives (fp_rect, fp_line, fp_circle, fp_arc, fp_poly, fp_text)
        for fp_tag in ("fp_rect", "fp_line", "fp_circle", "fp_arc", "fp_poly", "fp_text"):
            for _, _, child in extract_balanced_blocks(fp_block, fp_tag, 1):
                layer_m = re.search(r'\(layer\s+"([^"]+)"\)', child)
                layer = layer_m.group(1) if layer_m else "F.SilkS"

                if fp_tag == "fp_rect":
                    w_block = rect_to_poly_if_rotated(child, fp_x, fp_y, fp_rot)
                    actual_kind = "fp_poly" if w_block.lstrip().startswith("(fp_poly") else "fp_rect"
                else:
                    w_block = transform_sexpr_coords(
                        child,
                        to_world,
                        lambda a, r=fp_rot: a + r,
                    )
                    actual_kind = fp_tag

                # Resolve ${REFERENCE} placeholder if present
                if actual_kind == "fp_text":
                    w_block = w_block.replace("${REFERENCE}", fp_ref)

                items.append({
                    "source": "component",
                    "cat": "draw",
                    "domain": "copper" if layer.endswith(".Cu") else "non_copper",
                    "kind": actual_kind,
                    "layer": layer,
                    "raw": w_block,
                    "fp_ref": fp_ref,
                })

        # 1b. Component pads
        for _, _, pad_block in extract_balanced_blocks(fp_block, "pad", 1):
            clean_pad = strip_child_blocks(pad_block, ["net", "pinfunction", "pintype", "uuid"])
            # In a placed footprint the child pad `at` angle is already board-absolute while
            # the pad (x, y) stays footprint-local, so only coordinates are transformed.
            w_pad = transform_sexpr_coords(clean_pad, to_world, None).rstrip()
            if w_pad.endswith(")"):
                w_pad = w_pad[:-1].rstrip()
            w_pad = w_pad + f'\n\t(uuid "{uuid.uuid4()}")\n)'

            pad_hdr = re.search(r'\(pad\s+"([^"]*)"\s+(\S+)\s+(\S+)', w_pad)
            pad_num = pad_hdr.group(1) if pad_hdr else "1"
            pad_type = pad_hdr.group(2) if pad_hdr else "thru_hole"
            pad_shape = pad_hdr.group(3) if pad_hdr else "circle"

            layers_m = re.search(r"\(layers\s+([^\)]+)\)", w_pad)
            layers_str = layers_m.group(1) if layers_m else '"*.Cu" "*.Mask"'
            if '"*.Cu"' in layers_str or ("F.Cu" in layers_str and "B.Cu" in layers_str):
                cu_layer = "*.Cu"
            elif "B.Cu" in layers_str:
                cu_layer = "B.Cu"
            else:
                cu_layer = "F.Cu"

            items.append({
                "source": "component",
                "cat": "pad",
                "domain": "copper",
                "kind": "pad",
                "pad_type": pad_type,
                "pad_shape": pad_shape,
                "pad_num": pad_num,
                "layer": cu_layer,
                "raw": w_pad,
                "fp_ref": fp_ref,
            })

    # 2. Top-level board graphics (gr_* -> fp_*)
    for gr in ("gr_rect", "gr_line", "gr_circle", "gr_arc", "gr_poly", "gr_text"):
        fp_tag = gr.replace("gr_", "fp_", 1)
        for _, _, block in extract_balanced_blocks(top_level_text, gr):
            converted = re.sub(rf"^\(\s*{gr}\b", f"({fp_tag}", block, count=1)
            layer_m = re.search(r'\(layer\s+"([^"]+)"\)', converted)
            layer = layer_m.group(1) if layer_m else "F.SilkS"
            items.append({
                "source": "board",
                "cat": "board",
                "domain": "copper" if layer.endswith(".Cu") else "non_copper",
                "kind": fp_tag,
                "layer": layer,
                "raw": converted,
            })

    # 3. Top-level copper tracks (segment -> fp_line)
    for _, _, seg in extract_balanced_blocks(top_level_text, "segment"):
        s = parse_xy(seg, "start")
        e = parse_xy(seg, "end")
        if not (s and e):
            continue
        w_m = re.search(r"\(width\s+([0-9.\-]+)\)", seg)
        l_m = re.search(r'\(layer\s+"([^"]+)"\)', seg)
        width = float(w_m.group(1)) if w_m else 0.2
        layer = l_m.group(1) if l_m else "F.Cu"
        fp_line = (
            f"(fp_line\n"
            f"\t(start {s[0]:.6g} {s[1]:.6g})\n"
            f"\t(end {e[0]:.6g} {e[1]:.6g})\n"
            f"\t(stroke (width {width:.6g}) (type solid))\n"
            f'\t(layer "{layer}")\n'
            f'\t(uuid "{uuid.uuid4()}")\n'
            f")"
        )
        items.append({
            "source": "board",
            "cat": "board",
            "domain": "copper",
            "kind": "fp_line",
            "layer": layer,
            "raw": fp_line,
        })

    # 4. Top-level copper zones (zone outline -> fp_poly)
    for _, _, zone in extract_balanced_blocks(top_level_text, "zone"):
        l_m = re.search(r'\(layer\s+"([^"]+)"\)', zone)
        layer = l_m.group(1) if l_m else "F.Cu"
        polys = extract_balanced_blocks(zone, "polygon")
        if not polys:
            continue
        pts_blocks = extract_balanced_blocks(polys[0][2], "pts")
        if not pts_blocks:
            continue
        xy = re.findall(r"\(xy\s+([0-9.\-]+)\s+([0-9.\-]+)\)", pts_blocks[0][2])
        if len(xy) < 3:
            continue
        pts_str = " ".join(f"(xy {float(px):.6g} {float(py):.6g})" for px, py in xy)
        fp_poly = (
            f"(fp_poly\n\t(pts {pts_str})\n"
            f"\t(stroke (width 0.1) (type default))\n\t(fill no)\n"
            f'\t(layer "{layer}")\n\t(uuid "{uuid.uuid4()}")\n)'
        )
        items.append({
            "source": "board",
            "cat": "board",
            "domain": "copper" if layer.endswith(".Cu") else "non_copper",
            "kind": "fp_poly",
            "layer": layer,
            "raw": fp_poly,
        })

    # 5. Top-level vias -> thru_hole pads
    for idx, (_, _, via) in enumerate(extract_balanced_blocks(top_level_text, "via"), start=1):
        vx, vy, _ = parse_at(via)
        size_m = re.search(r"\(size\s+([0-9.\-]+)\)", via)
        drill_m = re.search(r"\(drill\s+([0-9.\-]+)\)", via)
        size_val = float(size_m.group(1)) if size_m else 1.5
        drill_val = float(drill_m.group(1)) if drill_m else 0.8
        pad_raw = (
            f'(pad "{idx}" thru_hole circle\n'
            f"\t(at {vx:.6g} {vy:.6g})\n"
            f"\t(size {size_val:.6g} {size_val:.6g})\n"
            f"\t(drill {drill_val:.6g})\n"
            f'\t(layers "*.Cu" "*.Mask")\n'
            f"\t(remove_unused_layers no)\n"
            f'\t(uuid "{uuid.uuid4()}")\n'
            f")"
        )
        items.append({
            "source": "board",
            "cat": "board",
            "domain": "copper",
            "kind": "pad",
            "pad_type": "via",
            "pad_shape": "circle",
            "pad_num": str(idx),
            "layer": "*.Cu",
            "raw": pad_raw,
            "size": size_val,
            "drill": drill_val,
        })

    if not items:
        raise ValueError("No convertible board elements or components found in clipboard.")
    return items


# --- Comprehensive KiCad Mirroring & Coordinate Transforms ---

def swap_layer_side(layer: str) -> str:
    if layer.startswith("F."):
        return "B." + layer[2:]
    if layer.startswith("B."):
        return "F." + layer[2:]
    return layer


def flip_layers_in_block(block: str) -> str:
    def repl_single(m: re.Match) -> str:
        return f'(layer "{swap_layer_side(m.group(1))}")'

    def repl_multi(m: re.Match) -> str:
        tokens = re.findall(r'"([^"]+)"', m.group(1))
        swapped = " ".join(f'"{swap_layer_side(t)}"' for t in tokens)
        return f"(layers {swapped})"

    out = re.sub(r'\(layer\s+"([^"]+)"\)', repl_single, block)
    out = re.sub(r"\(layers\s+([^\)]+)\)", repl_multi, out)
    return out


def mirror_block(block: str, mirror_x: bool, mirror_y: bool, flip_sides: bool) -> str:
    if not (mirror_x or mirror_y or flip_sides):
        return block

    sx = -1.0 if mirror_x else 1.0
    sy = -1.0 if mirror_y else 1.0

    def pt_fn(x: float, y: float) -> tuple[float, float]:
        return x * sx, y * sy

    def ang_fn(a: float) -> float:
        # Mirror X (x -> -x): theta -> 180 - theta
        # Mirror Y (y -> -y): theta -> -theta
        # Both (180 deg rotation): theta -> 180 + theta
        if mirror_x and mirror_y:
            return a + 180.0
        if mirror_x:
            return 180.0 - a
        if mirror_y:
            return -a
        return a

    out = transform_sexpr_coords(block, pt_fn, ang_fn)

    # Normalize fp_rect start/end so start <= end
    if out.lstrip().startswith("(fp_rect"):
        s = parse_xy(out, "start")
        e = parse_xy(out, "end")
        if s and e:
            out = re.sub(r"\(start\s+[^\)]+\)", f"(start {min(s[0], e[0]):.6g} {min(s[1], e[1]):.6g})", out)
            out = re.sub(r"\(end\s+[^\)]+\)", f"(end {max(s[0], e[0]):.6g} {max(s[1], e[1]):.6g})", out)

    # Swap chamfer corners on single-axis mirror
    if "(chamfer" in out and (mirror_x ^ mirror_y):
        def swap_chamfer(m: re.Match) -> str:
            mapped = []
            for c in m.group(1).split():
                if mirror_x:
                    c = c.replace("left", "TMP").replace("right", "left").replace("TMP", "right")
                if mirror_y:
                    c = c.replace("top", "TMP").replace("bottom", "top").replace("TMP", "bottom")
                mapped.append(c)
            return f"(chamfer {' '.join(mapped)})"

        out = re.sub(r"\(chamfer\s+([^\)]+)\)", swap_chamfer, out)

    # Text justification / mirror flag on odd number of reflections
    if out.lstrip().startswith("(fp_text") and (mirror_x ^ mirror_y):
        if "(justify" in out:
            def toggle_justify(m: re.Match) -> str:
                tokens = m.group(1).split()
                if mirror_x:
                    tokens = ["right" if t == "left" else ("left" if t == "right" else t) for t in tokens]
                if "mirror" in tokens:
                    tokens.remove("mirror")
                else:
                    tokens.append("mirror")
                return f"(justify {' '.join(tokens)})" if tokens else ""

            out = re.sub(r"\(justify\s+([^\)]+)\)", toggle_justify, out)
        else:
            out = re.sub(r"(\(effects\b)", r"\1 (justify mirror)", out, count=1)

    if flip_sides:
        out = flip_layers_in_block(out)

    return out


def compute_bounds(blocks: list[str]) -> tuple[float, float, float, float]:
    xs, ys = [], []
    for blk in blocks:
        r_pad = 0.0
        if blk.lstrip().startswith("(pad"):
            sz_m = re.search(r"\(size\s+([0-9.\-]+)\s+([0-9.\-]+)\)", blk)
            if sz_m:
                r_pad = max(float(sz_m.group(1)), float(sz_m.group(2))) / 2.0

        for m in re.finditer(r"\((at|start|end|center|mid|xy)\s+([0-9.\-]+)\s+([0-9.\-]+)", blk):
            x, y = float(m.group(2)), float(m.group(3))
            xs.extend([x - r_pad, x + r_pad])
            ys.extend([y - r_pad, y + r_pad])

    if not xs or not ys:
        return -10.0, -10.0, 10.0, 10.0
    return min(xs), min(ys), max(xs), max(ys)


def pad_outline_points(shape: str, w: float, h: float, rratio: float = 0.25, n: int = 12) -> list[tuple[float, float]]:
    """Return local (centered) outline points for a pad shape, for the 2D preview."""
    hw, hh = w / 2.0, h / 2.0
    if shape == "circle":
        r = hw
        return [(r * math.cos(2 * math.pi * i / n), r * math.sin(2 * math.pi * i / n)) for i in range(n)]
    if shape == "oval":
        if w >= h:
            r, L = hh, hw - hh
            pts = []
            for i in range(n + 1):
                a = math.radians(-90 + 180 * i / n)
                pts.append((L + r * math.cos(a), r * math.sin(a)))
            for i in range(n + 1):
                a = math.radians(90 + 180 * i / n)
                pts.append((-L + r * math.cos(a), r * math.sin(a)))
            return pts
        r, L = hw, hh - hw
        pts = []
        for i in range(n + 1):
            a = math.radians(180 * i / n)
            pts.append((r * math.cos(a), L + r * math.sin(a)))
        for i in range(n + 1):
            a = math.radians(180 + 180 * i / n)
            pts.append((r * math.cos(a), -L + r * math.sin(a)))
        return pts
    if shape == "roundrect":
        rr = min(min(w, h) * rratio, hw, hh)
        corners = [
            (hw - rr, -(hh - rr), -90, 0),
            (hw - rr, hh - rr, 0, 90),
            (-(hw - rr), hh - rr, 90, 180),
            (-(hw - rr), -(hh - rr), 180, 270),
        ]
        pts = []
        for cx, cy, a0, a1 in corners:
            for i in range(n + 1):
                a = math.radians(a0 + (a1 - a0) * i / n)
                pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
        return pts
    # rect / default
    return [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]


# --- GUI Application ---

LAYER_COLORS = {
    "Edge.Cuts": "#e6d845",
    "F.SilkS": "#4deeea",
    "B.SilkS": "#e84a9b",
    "F.Fab": "#a8a8a8",
    "B.Fab": "#6e6e6e",
    "F.CrtYd": "#b48ead",
    "B.CrtYd": "#81a1c1",
    "Dwgs.User": "#7ca6ff",
    "Cmts.User": "#8cd98c",
    "F.Cu": "#e06c75",
    "B.Cu": "#61afef",
    "*.Cu": "#d19a66",
}

ALL_CU = "All Copper Layers"
ALL_NONCU = "All Non-Copper Layers"

PAD_NUMBER_MODES = ("Keep original", "Sequential (1..N)", "Reference prefix (REF_1)")


class KiCadClipboardApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("KiCad PCB -> Footprint Exploder & Mirror Converter")
        self.geometry("1180x720")
        self.minsize(900, 560)

        self.all_items: list[dict] = []
        self.final_blocks: list[str] = []

        # Source extraction flags
        self.src_board_var = tk.BooleanVar(value=True)
        self.src_comp_draw_var = tk.BooleanVar(value=True)
        self.src_comp_pads_var = tk.BooleanVar(value=True)

        # Copper layer & primitive filters
        self.cu_layer_var = tk.StringVar(value=ALL_CU)
        self.cu_tht_var = tk.BooleanVar(value=True)
        self.cu_smd_var = tk.BooleanVar(value=True)
        self.cu_via_var = tk.BooleanVar(value=True)
        self.cu_track_var = tk.BooleanVar(value=True)
        self.via_npth_var = tk.BooleanVar(value=False)

        # Non-copper layer & primitive filters
        self.noncu_layer_var = tk.StringVar(value=ALL_NONCU)
        self.nc_rect_var = tk.BooleanVar(value=True)
        self.nc_line_var = tk.BooleanVar(value=True)
        self.nc_circle_var = tk.BooleanVar(value=True)
        self.nc_poly_var = tk.BooleanVar(value=True)
        self.nc_text_var = tk.BooleanVar(value=True)
        self.remap_edge_var = tk.BooleanVar(value=False)

        # Transform & Mirror flags
        self.mirror_x_var = tk.BooleanVar(value=False)
        self.mirror_y_var = tk.BooleanVar(value=False)
        self.flip_sides_var = tk.BooleanVar(value=False)
        self.center_origin_var = tk.BooleanVar(value=False)

        # Pad numbering
        self.pad_number_var = tk.StringVar(value=PAD_NUMBER_MODES[0])

        self._build_ui()
        self.canvas.bind("<Configure>", lambda e: self.redraw_preview())

    def _build_ui(self):
        # --- Top action bar ---
        top_bar = ttk.Frame(self, padding=(8, 6))
        top_bar.pack(side=tk.TOP, fill=tk.X)

        ttk.Button(top_bar, text="\U0001F4E5 Read & Explode Clipboard", command=self.on_read_clipboard).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self.btn_copy = ttk.Button(
            top_bar, text="\U0001F4CB Copy Footprint Ready", command=self.on_copy_output, state=tk.DISABLED
        )
        self.btn_copy.pack(side=tk.LEFT, padx=(0, 14))

        ttk.Label(top_bar, text="Extract Sources:", font=("Sans", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Checkbutton(top_bar, text="Board Items", variable=self.src_board_var, command=self.apply_pipeline).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Checkbutton(
            top_bar, text="Component Drawings", variable=self.src_comp_draw_var, command=self.apply_pipeline
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(
            top_bar, text="Component Pads", variable=self.src_comp_pads_var, command=self.apply_pipeline
        ).pack(side=tk.LEFT)

        # --- Filter & transform ribbon ---
        ribbon = ttk.Frame(self, padding=(8, 0, 8, 6))
        ribbon.pack(side=tk.TOP, fill=tk.X)

        # 1. Copper filter group
        cu_box = ttk.Labelframe(ribbon, text="Copper Layers & Primitives", padding=6)
        cu_box.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 6))
        self.cu_combo = ttk.Combobox(
            cu_box, textvariable=self.cu_layer_var, state="readonly", width=20, values=[ALL_CU]
        )
        self.cu_combo.pack(side=tk.TOP, anchor=tk.W, pady=(0, 4))
        self.cu_combo.bind("<<ComboboxSelected>>", lambda e: self.apply_pipeline())

        cu_row1 = ttk.Frame(cu_box)
        cu_row1.pack(side=tk.TOP, fill=tk.X)
        ttk.Checkbutton(cu_row1, text="THT Pads", variable=self.cu_tht_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Checkbutton(cu_row1, text="SMD Pads", variable=self.cu_smd_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Checkbutton(cu_row1, text="Vias", variable=self.cu_via_var, command=self.apply_pipeline).pack(side=tk.LEFT)

        cu_row2 = ttk.Frame(cu_box)
        cu_row2.pack(side=tk.TOP, fill=tk.X, pady=(2, 0))
        ttk.Checkbutton(cu_row2, text="Tracks/Poly", variable=self.cu_track_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Checkbutton(cu_row2, text="Vias as NPTH", variable=self.via_npth_var, command=self.apply_pipeline).pack(side=tk.LEFT)

        # 2. Non-copper filter group
        nc_box = ttk.Labelframe(ribbon, text="Non-Copper Layers & Primitives", padding=6)
        nc_box.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 6))
        self.noncu_combo = ttk.Combobox(
            nc_box, textvariable=self.noncu_layer_var, state="readonly", width=22, values=[ALL_NONCU]
        )
        self.noncu_combo.pack(side=tk.TOP, anchor=tk.W, pady=(0, 4))
        self.noncu_combo.bind("<<ComboboxSelected>>", lambda e: self.apply_pipeline())

        nc_row1 = ttk.Frame(nc_box)
        nc_row1.pack(side=tk.TOP, fill=tk.X)
        ttk.Checkbutton(nc_row1, text="Rects", variable=self.nc_rect_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Checkbutton(nc_row1, text="Lines/Arcs", variable=self.nc_line_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Checkbutton(nc_row1, text="Circles", variable=self.nc_circle_var, command=self.apply_pipeline).pack(side=tk.LEFT)

        nc_row2 = ttk.Frame(nc_box)
        nc_row2.pack(side=tk.TOP, fill=tk.X, pady=(2, 0))
        ttk.Checkbutton(nc_row2, text="Polygons", variable=self.nc_poly_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Checkbutton(nc_row2, text="Text", variable=self.nc_text_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Checkbutton(nc_row2, text="Edge.Cuts->Dwgs", variable=self.remap_edge_var, command=self.apply_pipeline).pack(side=tk.LEFT)

        # 3. Mirror & origin transform group
        tr_box = ttk.Labelframe(ribbon, text="Mirror & Origin Transform", padding=6)
        tr_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        tr_row1 = ttk.Frame(tr_box)
        tr_row1.pack(side=tk.TOP, fill=tk.X)
        ttk.Checkbutton(tr_row1, text="Mirror X (<->)", variable=self.mirror_x_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(tr_row1, text="Mirror Y (<->)", variable=self.mirror_y_var, command=self.apply_pipeline).pack(side=tk.LEFT)

        tr_row2 = ttk.Frame(tr_box)
        tr_row2.pack(side=tk.TOP, fill=tk.X, pady=(4, 0))
        ttk.Checkbutton(tr_row2, text="Flip Sides (F.*<->B.*)", variable=self.flip_sides_var, command=self.apply_pipeline).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(tr_row2, text="Center Origin (0,0)", variable=self.center_origin_var, command=self.apply_pipeline).pack(side=tk.LEFT)

        tr_row3 = ttk.Frame(tr_box)
        tr_row3.pack(side=tk.TOP, fill=tk.X, pady=(4, 0))
        ttk.Label(tr_row3, text="Pad numbering:").pack(side=tk.LEFT, padx=(0, 4))
        pad_combo = ttk.Combobox(
            tr_row3, textvariable=self.pad_number_var, state="readonly", width=24, values=list(PAD_NUMBER_MODES)
        )
        pad_combo.pack(side=tk.LEFT)
        pad_combo.bind("<<ComboboxSelected>>", lambda e: self.apply_pipeline())

        # --- Status bar ---
        self.status_var = tk.StringVar(value="Ready - copy board items/components in KiCad PCB Editor, then click Read & Explode.")
        ttk.Label(self, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W, padding=(8, 4)).pack(
            side=tk.BOTTOM, fill=tk.X
        )

        # --- Split preview / code pane ---
        paned = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

        left_frame = ttk.Labelframe(paned, text="2D Footprint Preview (Origin Crosshair = Red)", padding=4)
        paned.add(left_frame, weight=3)
        self.canvas = tk.Canvas(left_frame, bg="#181a1f", highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        right_frame = ttk.Labelframe(paned, text="Generated Footprint S-Expression", padding=4)
        paned.add(right_frame, weight=2)
        scroll_y = ttk.Scrollbar(right_frame)
        scroll_y.pack(side=tk.RIGHT, fill=tk.Y)
        self.output_text = tk.Text(
            right_frame,
            wrap=tk.NONE,
            font=("Monospace", 9),
            bg="#1e2127",
            fg="#dcdfe4",
            insertbackground="#ffffff",
            yscrollcommand=scroll_y.set,
        )
        self.output_text.pack(fill=tk.BOTH, expand=True)
        scroll_y.config(command=self.output_text.yview)

    def on_read_clipboard(self):
        try:
            raw = get_clipboard()
            self.all_items = parse_pcb_clipboard(raw)

            # Populate dropdowns dynamically from what is actually present
            cu_layers = sorted({it["layer"] for it in self.all_items if it["domain"] == "copper"})
            noncu_layers = sorted({it["layer"] for it in self.all_items if it["domain"] == "non_copper"})

            self.cu_combo["values"] = [ALL_CU] + cu_layers
            self.cu_layer_var.set(ALL_CU)

            self.noncu_combo["values"] = [ALL_NONCU] + noncu_layers
            self.noncu_layer_var.set(ALL_NONCU)

            self.btn_copy.config(state=tk.NORMAL)
            self.apply_pipeline()
        except Exception as exc:
            messagebox.showerror("Clipboard Parse Error", str(exc))
            self.status_var.set(f"Error: {exc}")

    def apply_pipeline(self):
        if not self.all_items:
            return

        selected_cu = self.cu_layer_var.get()
        selected_noncu = self.noncu_layer_var.get()

        # 1. Filter
        filtered: list[dict] = []
        for it in self.all_items:
            src, kind, domain, layer = it["source"], it["kind"], it["domain"], it["layer"]

            if src == "board" and not self.src_board_var.get():
                continue
            if src == "component":
                if kind == "pad" and not self.src_comp_pads_var.get():
                    continue
                if kind != "pad" and not self.src_comp_draw_var.get():
                    continue

            if domain == "copper":
                if selected_cu != ALL_CU and layer != selected_cu:
                    continue
                if kind == "pad":
                    ptype = it.get("pad_type", "")
                    if ptype == "via" and not self.cu_via_var.get():
                        continue
                    if ptype == "smd" and not self.cu_smd_var.get():
                        continue
                    if ptype in ("thru_hole", "np_thru_hole", "connect") and not self.cu_tht_var.get():
                        continue
                elif not self.cu_track_var.get():
                    continue
            else:
                if selected_noncu != ALL_NONCU and layer != selected_noncu:
                    continue
                if kind == "fp_rect" and not self.nc_rect_var.get():
                    continue
                if kind in ("fp_line", "fp_arc") and not self.nc_line_var.get():
                    continue
                if kind == "fp_circle" and not self.nc_circle_var.get():
                    continue
                if kind == "fp_poly" and not self.nc_poly_var.get():
                    continue
                if kind == "fp_text" and not self.nc_text_var.get():
                    continue

            filtered.append(it)

        # 2. Build blocks: via->NPTH, Edge.Cuts remap, pad numbering, then mirror
        mx = self.mirror_x_var.get()
        my = self.mirror_y_var.get()
        fl = self.flip_sides_var.get()
        pad_mode = self.pad_number_var.get()
        pad_counter = 0

        transformed_blocks: list[str] = []
        for it in filtered:
            blk = it["raw"]

            if it["kind"] == "pad":
                if it.get("pad_type") == "via" and self.via_npth_var.get():
                    at_x, at_y, _ = parse_at(blk)
                    drill = it.get("drill", 0.8)
                    blk = (
                        f'(pad "" np_thru_hole circle\n'
                        f"\t(at {at_x:.6g} {at_y:.6g})\n"
                        f"\t(size {drill:.6g} {drill:.6g})\n"
                        f"\t(drill {drill:.6g})\n"
                        f'\t(layers "*.Cu" "*.Mask")\n'
                        f'\t(uuid "{uuid.uuid4()}")\n'
                        f")"
                    )
                if pad_mode != "Keep original":
                    pad_counter += 1
                    new_num = (
                        str(pad_counter)
                        if pad_mode == "Sequential (1..N)"
                        else f"{it.get('fp_ref', 'P')}_{pad_counter}"
                    )
                    blk = re.sub(r'^\(pad\s+"[^"]*"', f'(pad "{new_num}"', blk, count=1)

            if self.remap_edge_var.get() and '(layer "Edge.Cuts")' in blk:
                blk = blk.replace('(layer "Edge.Cuts")', '(layer "Dwgs.User")')

            blk = mirror_block(blk, mx, my, fl)
            transformed_blocks.append(blk)

        # 3. Optional Center Origin (0, 0)
        if self.center_origin_var.get() and transformed_blocks:
            min_x, min_y, max_x, max_y = compute_bounds(transformed_blocks)
            dx = -(min_x + max_x) / 2.0
            dy = -(min_y + max_y) / 2.0
            transformed_blocks = [
                transform_sexpr_coords(b, lambda x, y, dx=dx, dy=dy: (x + dx, y + dy))
                for b in transformed_blocks
            ]

        self.final_blocks = transformed_blocks

        # 4. Assemble the KiCad 10.0 footprint S-expression
        header = (
            f'(footprint "clipboard:{uuid.uuid4()}"\n'
            f"\t(version 20260206)\n"
            f'\t(generator "pcbnew")\n'
            f'\t(generator_version "10.0")\n'
            f'\t(layer "F.Cu")\n'
            f'\t(uuid "{uuid.uuid4()}")\n'
            f"\t(at 0 0)\n"
            f'\t(property "Reference" ""\n'
            f"\t\t(at 0 0 0)\n"
            f'\t\t(layer "F.SilkS")\n'
            f'\t\t(uuid "{uuid.uuid4()}")\n'
            f"\t\t(effects (font (size 1.27 1.27)))\n"
            f"\t)\n"
            f'\t(property "Value" ""\n'
            f"\t\t(at 0 0 0)\n"
            f'\t\t(layer "F.Fab")\n'
            f'\t\t(uuid "{uuid.uuid4()}")\n'
            f"\t\t(effects (font (size 1.27 1.27)))\n"
            f"\t)\n"
            f"\t(duplicate_pad_numbers_are_jumpers no)\n"
        )
        body = "\n".join("\t" + b.replace("\n", "\n\t") for b in self.final_blocks)
        footer = "\n\t(embedded_fonts no)\n)" if body else "\t(embedded_fonts no)\n)"

        self.output_text.delete("1.0", tk.END)
        self.output_text.insert("1.0", header + body + footer)
        self.redraw_preview()
        self.status_var.set(
            f"Showing {len(self.final_blocks)} of {len(self.all_items)} exploded item(s)."
        )

    def on_copy_output(self):
        text = self.output_text.get("1.0", tk.END).strip()
        if not text:
            return
        try:
            set_clipboard(text)
            self.status_var.set("Copied footprint to clipboard! Ready to paste (Ctrl+V) in KiCad Footprint Editor.")
        except Exception as exc:
            messagebox.showerror("Clipboard Write Error", str(exc))

    def redraw_preview(self):
        self.canvas.delete("all")
        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        if w < 20 or h < 20:
            return

        if not self.final_blocks:
            self.canvas.create_text(
                w / 2, h / 2,
                text="No items selected.\nClick 'Read & Explode Clipboard' or adjust filters.",
                fill="#7f848e", font=("Sans", 11), justify=tk.CENTER,
            )
            return

        min_x, min_y, max_x, max_y = compute_bounds(self.final_blocks)
        min_x, min_y = min(min_x, 0.0), min(min_y, 0.0)
        max_x, max_y = max(max_x, 0.0), max(max_y, 0.0)

        span_x = max(max_x - min_x, 1.0)
        span_y = max(max_y - min_y, 1.0)
        margin = 44.0
        scale = min((w - 2 * margin) / span_x, (h - 2 * margin) / span_y)

        cx_world = (min_x + max_x) / 2.0
        cy_world = (min_y + max_y) / 2.0

        def to_px(wx: float, wy: float) -> tuple[float, float]:
            return (w / 2.0) + (wx - cx_world) * scale, (h / 2.0) + (wy - cy_world) * scale

        # Origin (0, 0) crosshair with edge-safe label
        ox, oy = to_px(0.0, 0.0)
        self.canvas.create_line(ox - 14, oy, ox + 14, oy, fill="#e06c75", width=1.5)
        self.canvas.create_line(ox, oy - 14, ox, oy + 14, fill="#e06c75", width=1.5)
        if ox > w - 65:
            self.canvas.create_text(ox - 10, oy - 10, text="(0,0)", fill="#e06c75", font=("Monospace", 8), anchor=tk.SE)
        else:
            self.canvas.create_text(ox + 10, oy - 10, text="(0,0)", fill="#e06c75", font=("Monospace", 8), anchor=tk.SW)

        for blk in self.final_blocks:
            layer_m = re.search(r'\(layer\s+"([^"]+)"\)', blk)
            layer = layer_m.group(1) if layer_m else "F.SilkS"
            color = LAYER_COLORS.get(layer, "#61afef")

            if blk.startswith("(fp_rect"):
                s, e = parse_xy(blk, "start"), parse_xy(blk, "end")
                if s and e:
                    x1, y1 = to_px(*s)
                    x2, y2 = to_px(*e)
                    self.canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=2)

            elif blk.startswith("(fp_line"):
                s, e = parse_xy(blk, "start"), parse_xy(blk, "end")
                if s and e:
                    x1, y1 = to_px(*s)
                    x2, y2 = to_px(*e)
                    self.canvas.create_line(x1, y1, x2, y2, fill=color, width=2)

            elif blk.startswith("(fp_arc"):
                s, m_pt, e = parse_xy(blk, "start"), parse_xy(blk, "mid"), parse_xy(blk, "end")
                if s and m_pt and e:
                    pts = [to_px(*s), to_px(*m_pt), to_px(*e)]
                    self.canvas.create_line(*[c for p in pts for c in p], smooth=True, fill=color, width=2)

            elif blk.startswith("(fp_circle"):
                c_pt, e_pt = parse_xy(blk, "center"), parse_xy(blk, "end")
                if c_pt and e_pt:
                    r = math.hypot(e_pt[0] - c_pt[0], e_pt[1] - c_pt[1])
                    x1, y1 = to_px(c_pt[0] - r, c_pt[1] - r)
                    x2, y2 = to_px(c_pt[0] + r, c_pt[1] + r)
                    self.canvas.create_oval(x1, y1, x2, y2, outline=color, width=2)

            elif blk.startswith("(fp_poly"):
                pts = [
                    coord
                    for m in re.finditer(r"\(xy\s+([0-9.\-]+)\s+([0-9.\-]+)\)", blk)
                    for coord in to_px(float(m.group(1)), float(m.group(2)))
                ]
                if len(pts) >= 6:
                    self.canvas.create_polygon(pts, outline=color, fill="", width=2)

            elif blk.startswith("(fp_text"):
                tx, ty, _ = parse_at(blk)
                px, py = to_px(tx, ty)
                txt_m = re.search(r'\(fp_text\s+\S+\s+"([^"]*)"', blk)
                label = txt_m.group(1) if txt_m else "TXT"
                self.canvas.create_text(px, py, text=label, fill=color, font=("Monospace", 8))

            elif blk.startswith("(pad"):
                px_w, py_w, pang = parse_at(blk)
                px, py = to_px(px_w, py_w)
                hdr = re.search(r'\(pad\s+"([^"]*)"\s+(\S+)\s+(\S+)', blk)
                pnum = hdr.group(1) if hdr else ""
                ptype = hdr.group(2) if hdr else "thru_hole"
                pshape = hdr.group(3) if hdr else "circle"

                sz_m = re.search(r"\(size\s+([0-9.\-]+)\s+([0-9.\-]+)\)", blk)
                sw = float(sz_m.group(1)) if sz_m else 1.5
                sh = float(sz_m.group(2)) if sz_m else 1.5

                dr_m = re.search(r"\(drill\s+([0-9.\-]+)\)", blk)
                dr = float(dr_m.group(1)) if dr_m else 0.0

                rr_m = re.search(r"\(roundrect_rratio\s+([0-9.\-]+)\)", blk)
                rratio = float(rr_m.group(1)) if rr_m else 0.25

                if ptype != "np_thru_hole":
                    pts = []
                    for lx, ly in pad_outline_points(pshape, sw, sh, rratio):
                        rx, ry = rotate_point(lx, ly, pang)
                        px2, py2 = to_px(px_w + rx, py_w + ry)
                        pts.extend([px2, py2])
                    self.canvas.create_polygon(pts, fill="#d19a66", outline="#e5c07b", width=1.5)

                if dr > 0:
                    rd = max((dr / 2.0) * scale, 2.0)
                    self.canvas.create_oval(
                        px - rd, py - rd, px + rd, py + rd,
                        fill="#181a1f", outline="#abb2bf" if ptype == "np_thru_hole" else "#282c34", width=1.2,
                    )
                if pnum:
                    self.canvas.create_text(
                        px, py - max((sh / 2.0) * scale, 4.0) - 7,
                        text=pnum, fill="#98c379", font=("Monospace", 8, "bold"),
                    )

        bw, bh = max_x - min_x, max_y - min_y
        self.canvas.create_text(
            10, h - 10,
            text=f"Bounds: {bw:.2f} x {bh:.2f} mm",
            fill="#abb2bf", font=("Monospace", 9), anchor=tk.SW,
        )


if __name__ == "__main__":
    app = KiCadClipboardApp()
    app.mainloop()
