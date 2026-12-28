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
        "Copy items in KiCad PCB Editor first (and ensure 'xclip' or 'wl-clipboard' is installed)."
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


# --- S-Expression Parsing & Conversion ---

def extract_balanced_blocks(text: str, keyword: str) -> list[str]:
    blocks = []
    pattern = re.compile(rf"\(\s*{re.escape(keyword)}\b")
    pos = 0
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
                    blocks.append(text[start : i + 1])
                    pos = i + 1
                    break
        else:
            break
    return blocks


def parse_xy_tag(block: str, tag: str) -> tuple[float, float] | None:
    m = re.search(rf"\({tag}\s+([0-9.\-]+)\s+([0-9.\-]+)", block)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


def parse_pcb_items(pcb_text: str) -> list[dict]:
    if "(kicad_pcb" not in pcb_text:
        raise ValueError("Clipboard does not contain '(kicad_pcb' data.")

    items = []
    gr_types = ["gr_rect", "gr_line", "gr_circle", "gr_arc", "gr_poly", "gr_text"]
    for gr in gr_types:
        fp_tag = gr.replace("gr_", "fp_", 1)
        for block in extract_balanced_blocks(pcb_text, gr):
            converted = re.sub(rf"^\(\s*{gr}\b", f"({fp_tag}", block, count=1)
            layer_m = re.search(r'\(layer\s+"([^"]+)"\)', block)
            layer = layer_m.group(1) if layer_m else "F.SilkS"
            items.append({
                "kind": fp_tag,
                "raw": converted,
                "layer": layer,
                "start": parse_xy_tag(block, "start"),
                "end": parse_xy_tag(block, "end"),
                "center": parse_xy_tag(block, "center"),
                "mid": parse_xy_tag(block, "mid"),
                "at": parse_xy_tag(block, "at"),
            })

    for idx, via_block in enumerate(extract_balanced_blocks(pcb_text, "via"), start=1):
        at_xy = parse_xy_tag(via_block, "at") or (0.0, 0.0)
        size_m = re.search(r"\(size\s+([0-9.\-]+)\)", via_block)
        drill_m = re.search(r"\(drill\s+([0-9.\-]+)\)", via_block)
        size_val = float(size_m.group(1)) if size_m else 1.5
        drill_val = float(drill_m.group(1)) if drill_m else 0.8
        items.append({
            "kind": "pad",
            "num": str(idx),
            "at": at_xy,
            "size": size_val,
            "drill": drill_val,
        })

    if not items:
        raise ValueError("No convertible graphical shapes or vias found in clipboard.")
    return items


def shift_block_coords(block: str, dx: float, dy: float) -> str:
    def repl(match: re.Match) -> str:
        tag = match.group(1)
        x = float(match.group(2)) + dx
        y = float(match.group(3)) + dy
        rest = match.group(4)
        return f"({tag} {x:.6g} {y:.6g}{rest})"

    return re.sub(
        r"\((at|start|end|center|mid|xy)\s+([0-9.\-]+)\s+([0-9.\-]+)([^\)]*)\)",
        repl,
        block,
    )


def compute_bounds(items: list[dict]) -> tuple[float, float, float, float]:
    xs, ys = [], []
    for it in items:
        for key in ("start", "end", "center", "mid", "at"):
            pt = it.get(key)
            if pt:
                r = (it.get("size", 0.0) / 2.0) if it["kind"] == "pad" else 0.0
                xs.extend([pt[0] - r, pt[0] + r])
                ys.extend([pt[1] - r, pt[1] + r])
        if it["kind"] == "fp_poly":
            for m in re.finditer(r"\(xy\s+([0-9.\-]+)\s+([0-9.\-]+)\)", it["raw"]):
                xs.append(float(m.group(1)))
                ys.append(float(m.group(2)))
    if not xs or not ys:
        return -10.0, -10.0, 10.0, 10.0
    return min(xs), min(ys), max(xs), max(ys)


def build_footprint(
    items: list[dict],
    center_origin: bool = False,
    non_plated: bool = False,
    remap_edge_cuts: bool = False,
) -> tuple[str, list[dict]]:
    dx, dy = 0.0, 0.0
    if center_origin:
        min_x, min_y, max_x, max_y = compute_bounds(items)
        dx = -(min_x + max_x) / 2.0
        dy = -(min_y + max_y) / 2.0

    shifted_items = []
    body_lines = []

    for it in items:
        if it["kind"] == "pad":
            nx = it["at"][0] + dx
            ny = it["at"][1] + dy
            if non_plated:
                pad_sexpr = (
                    f'\t(pad "" np_thru_hole circle\n'
                    f"\t\t(at {nx:.6g} {ny:.6g})\n"
                    f"\t\t(size {it['drill']:.6g} {it['drill']:.6g})\n"
                    f"\t\t(drill {it['drill']:.6g})\n"
                    f'\t\t(layers "*.Cu" "*.Mask")\n'
                    f'\t\t(uuid "{uuid.uuid4()}")\n'
                    f"\t)"
                )
            else:
                pad_sexpr = (
                    f'\t(pad "{it["num"]}" thru_hole circle\n'
                    f"\t\t(at {nx:.6g} {ny:.6g})\n"
                    f"\t\t(size {it['size']:.6g} {it['size']:.6g})\n"
                    f"\t\t(drill {it['drill']:.6g})\n"
                    f'\t\t(layers "*.Cu" "*.Mask")\n'
                    f"\t\t(remove_unused_layers no)\n"
                    f'\t\t(uuid "{uuid.uuid4()}")\n'
                    f"\t)"
                )
            body_lines.append(pad_sexpr)
            shifted_items.append({**it, "at": (nx, ny), "non_plated": non_plated})
        else:
            raw_block = shift_block_coords(it["raw"], dx, dy) if center_origin else it["raw"]
            layer = it["layer"]
            if remap_edge_cuts and layer == "Edge.Cuts":
                raw_block = re.sub(r'\(layer\s+"Edge\.Cuts"\)', '(layer "Dwgs.User")', raw_block)
                layer = "Dwgs.User"
            body_lines.append("\t" + raw_block.replace("\n", "\n\t"))
            new_it = {**it, "raw": raw_block, "layer": layer}
            for key in ("start", "end", "center", "mid", "at"):
                if it.get(key):
                    new_it[key] = (it[key][0] + dx, it[key][1] + dy)
            shifted_items.append(new_it)

    fp_uuid = uuid.uuid4()
    header = (
        f'(footprint "clipboard:{fp_uuid}"\n'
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
    footer = "\t(embedded_fonts no)\n)"
    return header + "\n".join(body_lines) + "\n" + footer, shifted_items


# --- GUI Application ---

LAYER_COLORS = {
    "Edge.Cuts": "#e6d845",
    "F.SilkS": "#4deeea",
    "B.SilkS": "#e84a9b",
    "F.Fab": "#a8a8a8",
    "B.Fab": "#6e6e6e",
    "Dwgs.User": "#7ca6ff",
    "Cmts.User": "#8cd98c",
}


class KiCadClipboardApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("KiCad PCB → Footprint Clipboard Converter")
        self.geometry("980x620")
        self.minsize(760, 500)

        self.parsed_items: list[dict] = []
        self.converted_items: list[dict] = []
        self.center_var = tk.BooleanVar(value=False)
        self.npth_var = tk.BooleanVar(value=False)
        self.remap_edge_var = tk.BooleanVar(value=False)

        self._build_ui()
        self.canvas.bind("<Configure>", lambda e: self.redraw_preview())

    def _build_ui(self):
        # Top Toolbar
        toolbar = ttk.Frame(self, padding=8)
        toolbar.pack(side=tk.TOP, fill=tk.X)

        self.btn_read = ttk.Button(
            toolbar, text="📥 Read & Convert", command=self.on_read_convert
        )
        self.btn_read.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_copy = ttk.Button(
            toolbar, text="📋 Copy Footprint", command=self.on_copy_output, state=tk.DISABLED
        )
        self.btn_copy.pack(side=tk.LEFT, padx=(0, 14))

        ttk.Checkbutton(
            toolbar,
            text="Center Origin (0,0)",
            variable=self.center_var,
            command=self.recompute_output,
        ).pack(side=tk.LEFT, padx=(0, 10))

        ttk.Checkbutton(
            toolbar,
            text="Non-Plated Holes (NPTH)",
            variable=self.npth_var,
            command=self.recompute_output,
        ).pack(side=tk.LEFT, padx=(0, 10))

        ttk.Checkbutton(
            toolbar,
            text="Edge.Cuts → Dwgs.User",
            variable=self.remap_edge_var,
            command=self.recompute_output,
        ).pack(side=tk.LEFT)

        self.status_var = tk.StringVar(value="Ready — copy items in KiCad PCB Editor, then click Read & Convert.")
        status_bar = ttk.Label(self, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W, padding=(8, 4))
        status_bar.pack(side=tk.BOTTOM, fill=tk.X)

        # Split Pane
        paned = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

        left_frame = ttk.Labelframe(paned, text="2D Footprint Preview (Origin Crosshair = Red)", padding=4)
        paned.add(left_frame, weight=3)

        self.canvas = tk.Canvas(left_frame, bg="#181a1f", highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        right_frame = ttk.Labelframe(paned, text="Converted Footprint S-Expression", padding=4)
        paned.add(right_frame, weight=2)

        text_scroll = ttk.Scrollbar(right_frame)
        text_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.output_text = tk.Text(
            right_frame,
            wrap=tk.NONE,
            font=("Monospace", 9),
            bg="#1e2127",
            fg="#dcdfe4",
            insertbackground="#ffffff",
            yscrollcommand=text_scroll.set,
        )
        self.output_text.pack(fill=tk.BOTH, expand=True)
        text_scroll.config(command=self.output_text.yview)

    def on_read_convert(self):
        try:
            raw = get_clipboard()
            self.parsed_items = parse_pcb_items(raw)
            self.recompute_output()
            self.btn_copy.config(state=tk.NORMAL)
            self.status_var.set(f"Converted {len(self.parsed_items)} item(s). Review preview and click Copy Footprint.")
        except Exception as exc:
            messagebox.showerror("Clipboard Read Error", str(exc))
            self.status_var.set(f"Error: {exc}")

    def recompute_output(self):
        if not self.parsed_items:
            return
        fp_text, self.converted_items = build_footprint(
            self.parsed_items,
            center_origin=self.center_var.get(),
            non_plated=self.npth_var.get(),
            remap_edge_cuts=self.remap_edge_var.get(),
        )
        self.output_text.delete("1.0", tk.END)
        self.output_text.insert("1.0", fp_text)
        self.redraw_preview()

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

        if not self.converted_items:
            self.canvas.create_text(
                w / 2,
                h / 2,
                text="No footprint loaded.\nClick 'Read & Convert'.",
                fill="#7f848e",
                font=("Sans", 11),
                justify=tk.CENTER,
            )
            return

        min_x, min_y, max_x, max_y = compute_bounds(self.converted_items)
        min_x = min(min_x, 0.0)
        min_y = min(min_y, 0.0)
        max_x = max(max_x, 0.0)
        max_y = max(max_y, 0.0)

        span_x = max(max_x - min_x, 1.0)
        span_y = max(max_y - min_y, 1.0)
        margin = 44.0
        scale = min((w - 2 * margin) / span_x, (h - 2 * margin) / span_y)

        cx_world = (min_x + max_x) / 2.0
        cy_world = (min_y + max_y) / 2.0

        def to_px(wx: float, wy: float) -> tuple[float, float]:
            px = (w / 2.0) + (wx - cx_world) * scale
            py = (h / 2.0) + (wy - cy_world) * scale
            return px, py

        # Draw Origin (0, 0) Crosshair with edge-aware label flip
        ox, oy = to_px(0.0, 0.0)
        self.canvas.create_line(ox - 14, oy, ox + 14, oy, fill="#e06c75", width=1.5)
        self.canvas.create_line(ox, oy - 14, ox, oy + 14, fill="#e06c75", width=1.5)
        if ox > w - 65:
            self.canvas.create_text(ox - 10, oy - 10, text="(0,0)", fill="#e06c75", font=("Monospace", 8), anchor=tk.SE)
        else:
            self.canvas.create_text(ox + 10, oy - 10, text="(0,0)", fill="#e06c75", font=("Monospace", 8), anchor=tk.SW)

        # Draw Graphics & Pads
        for it in self.converted_items:
            kind = it["kind"]
            color = LAYER_COLORS.get(it.get("layer", ""), "#61afef")

            if kind == "fp_rect" and it["start"] and it["end"]:
                x1, y1 = to_px(*it["start"])
                x2, y2 = to_px(*it["end"])
                self.canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=2)

            elif kind == "fp_line" and it["start"] and it["end"]:
                x1, y1 = to_px(*it["start"])
                x2, y2 = to_px(*it["end"])
                self.canvas.create_line(x1, y1, x2, y2, fill=color, width=2)

            elif kind == "fp_arc" and it["start"] and it["mid"] and it["end"]:
                pts = [to_px(*it["start"]), to_px(*it["mid"]), to_px(*it["end"])]
                flat = [coord for pt in pts for coord in pt]
                self.canvas.create_line(*flat, smooth=True, fill=color, width=2)

            elif kind == "fp_circle" and it["center"] and it["end"]:
                cx, cy = it["center"]
                ex, ey = it["end"]
                r = math.hypot(ex - cx, ey - cy)
                x1, y1 = to_px(cx - r, cy - r)
                x2, y2 = to_px(cx + r, cy + r)
                self.canvas.create_oval(x1, y1, x2, y2, outline=color, width=2)

            elif kind == "fp_poly":
                pts = []
                for m in re.finditer(r"\(xy\s+([0-9.\-]+)\s+([0-9.\-]+)\)", it["raw"]):
                    pts.extend(to_px(float(m.group(1)), float(m.group(2))))
                if len(pts) >= 6:
                    self.canvas.create_polygon(pts, outline=color, fill="", width=2)

            elif kind == "fp_text" and it["at"]:
                tx, ty = to_px(*it["at"])
                txt_m = re.search(r'\(fp_text\s+\S+\s+"([^"]*)"', it["raw"])
                label = txt_m.group(1) if txt_m else "TXT"
                self.canvas.create_text(tx, ty, text=label, fill=color, font=("Monospace", 9))

            elif kind == "pad":
                px, py = to_px(*it["at"])
                is_npth = it.get("non_plated", False)
                r_drill = max((it["drill"] / 2.0) * scale, 2.5)
                r_pad = r_drill if is_npth else max((it["size"] / 2.0) * scale, 4.5)

                if not is_npth:
                    self.canvas.create_oval(
                        px - r_pad, py - r_pad, px + r_pad, py + r_pad,
                        fill="#d19a66", outline="#e5c07b", width=1.5
                    )
                self.canvas.create_oval(
                    px - r_drill, py - r_drill, px + r_drill, py + r_drill,
                    fill="#181a1f", outline="#abb2bf" if is_npth else "#282c34", width=1.2
                )
                label_txt = f"Ø{it['drill']:g}" if is_npth else f"#{it['num']}"
                self.canvas.create_text(
                    px, py - r_pad - 8, text=label_txt, fill="#98c379", font=("Monospace", 8, "bold")
                )

        bw = max_x - min_x
        bh = max_y - min_y
        self.canvas.create_text(
            10, h - 10,
            text=f"Bounds: {bw:.2f} × {bh:.2f} mm",
            fill="#abb2bf",
            font=("Monospace", 9),
            anchor=tk.SW,
        )


if __name__ == "__main__":
    app = KiCadClipboardApp()
    app.mainloop()

