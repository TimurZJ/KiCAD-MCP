"""
Footprint Creator for KiCAD MCP Server

Creates and edits .kicad_mod footprint files using raw text/S-Expression generation.
Supports THT and SMD pads, courtyard, silkscreen, and fab layer graphics.

KiCAD 9 .kicad_mod format reference:
  https://dev-docs.kicad.org/en/file-formats/sexpr-footprint/
"""

import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from commands.library_tables import (
    global_table_path,
    no_global_table_message,
    project_library_uri,
)
from utils.sexpr_format import escape_sexpr_string, match_paren, paren_delta

logger = logging.getLogger("kicad_interface")

KICAD9_FOOTPRINT_VERSION = "20241229"  # .kicad_mod footprint files


def _fmt(v: float) -> str:
    """Format a float without unnecessary trailing zeros."""
    return f"{v:g}"


class FootprintCreator:
    """
    Creates and edits KiCAD .kicad_mod footprint files via text generation.
    No sexpdata – pure f-string assembly to guarantee format correctness.
    """

    # ------------------------------------------------------------------ #
    #  Public API                                                          #
    # ------------------------------------------------------------------ #

    def create_footprint(
        self,
        library_path: str,
        name: str,
        description: str = "",
        tags: str = "",
        pads: Optional[List[Dict[str, Any]]] = None,
        courtyard: Optional[Dict[str, Any]] = None,
        silkscreen: Optional[Dict[str, Any]] = None,
        fab_layer: Optional[Dict[str, Any]] = None,
        ref_position: Optional[Dict[str, float]] = None,
        value_position: Optional[Dict[str, float]] = None,
        features: Optional[List[Dict[str, Any]]] = None,
        attr: str = "",
        value_text: Optional[str] = None,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        """
        Create a new .kicad_mod footprint file.

        Parameters
        ----------
        library_path : str
            Path to the .pretty directory (created if missing).
        name : str
            Footprint name, e.g. "R_0603_Custom".
        description : str
            Human-readable description.
        tags : str
            Space-separated tag string.
        pads : list of dicts
            Each pad dict supports:
              number      (str)  – pad number / net name, e.g. "1"
              type        (str)  – "smd" | "thru_hole" | "np_thru_hole"
              shape       (str)  – "rect" | "circle" | "oval" | "roundrect"
              at          (dict) – {"x": float, "y": float, "angle": float (opt)}
              size        (dict) – {"w": float, "h": float}
              drill       (float or dict) – scalar for round drill, dict for oval:
                                            {"w": float, "h": float}
              layers      (list) – override default layer list
              roundrect_ratio (float) – 0.0..0.5 for roundrect shape
        courtyard : dict or None
            {"x1": float, "y1": float, "x2": float, "y2": float, "width": float}
        silkscreen : dict or None
            {"x1": float, "y1": float, "x2": float, "y2": float, "width": float}
        fab_layer : dict or None
            {"x1": float, "y1": float, "x2": float, "y2": float, "width": float}
        ref_position : dict or None – {"x": float, "y": float}
        value_position : dict or None – {"x": float, "y": float}
        features : list of dicts or None
            Arbitrary geometry primitives, written verbatim (see
            ``_feature_lines``): line / rect / circle / arc / poly / text / pad.
            Each carries a "layer" (default "F.Fab"), a stroke "width" and,
            where meaningful, a "fill". This is the escape hatch for the shapes
            the rectangle shortcuts above cannot express.
        attr : str
            Footprint attributes, e.g. "smd", "through_hole" or
            "smd exclude_from_pos_files exclude_from_bom".
        value_text : str or None
            Text of the Value field (defaults to ``name``).
        overwrite : bool
            If False (default), raise if file already exists.

        Returns
        -------
        dict with "success", "path", "pad_count"
        """
        lib = Path(library_path)
        if not lib.suffix == ".pretty":
            lib = lib.with_suffix(".pretty")
        lib.mkdir(parents=True, exist_ok=True)

        mod_path = lib / f"{name}.kicad_mod"
        if mod_path.exists() and not overwrite:
            return {
                "success": False,
                "error": f"Footprint already exists: {mod_path}. Use overwrite=true to replace.",
                "path": str(mod_path),
            }

        pads = pads or []
        lines: List[str] = []

        # ---- header ----
        lines.append(f'(footprint "{name}"')
        lines.append(f"  (version {KICAD9_FOOTPRINT_VERSION})")
        lines.append(f'  (generator "kicad-mcp")')
        lines.append(f'  (generator_version "9.0")')
        lines.append(f'  (layer "F.Cu")')
        if description:
            lines.append(f'  (descr "{_esc(description)}")')
        if tags:
            lines.append(f'  (tags "{_esc(tags)}")')
        if attr:
            lines.append(f"  (attr {attr})")
        lines.append("")

        # ---- reference / value text ----
        ref_x = ref_position.get("x", 0.0) if ref_position else 0.0
        ref_y = ref_position.get("y", -1.27) if ref_position else -1.27
        val_x = value_position.get("x", 0.0) if value_position else 0.0
        val_y = value_position.get("y", 1.27) if value_position else 1.27

        lines.append(f'  (property "Reference" "REF**" (at {_fmt(ref_x)} {_fmt(ref_y)} 0)')
        lines.append(f'    (layer "F.SilkS")')
        lines.append(f'    (uuid "{_new_uuid()}")')
        lines.append(f"    (effects (font (size 1 1) (thickness 0.15)))")
        lines.append(f"  )")
        lines.append(
            f'  (property "Value" "{_esc(value_text or name)}"'
            f" (at {_fmt(val_x)} {_fmt(val_y)} 0)"
        )
        lines.append(f'    (layer "F.Fab")')
        lines.append(f'    (uuid "{_new_uuid()}")')
        lines.append(f"    (effects (font (size 1 1) (thickness 0.15)))")
        lines.append(f"  )")
        lines.append(f'  (property "Datasheet" "" (at 0 0 0)')
        lines.append(f'    (layer "F.Fab")')
        lines.append(f'    (uuid "{_new_uuid()}")')
        lines.append(f"    (effects (font (size 1 1) (thickness 0.15)))")
        lines.append(f"  )")
        lines.append("")

        # ---- courtyard ----
        if courtyard:
            lines.extend(_rect_lines(courtyard, "F.CrtYd", default_width=0.05))

        # ---- silkscreen ----
        if silkscreen:
            lines.extend(_rect_lines(silkscreen, "F.SilkS", default_width=0.12))

        # ---- fab layer ----
        if fab_layer:
            lines.extend(_rect_lines(fab_layer, "F.Fab", default_width=0.1))

        # ---- explicit geometry (lines, circles, polys, arcs, text) ----
        for feature in features or []:
            lines.extend(_feature_lines(feature))

        # ---- pads ----
        for pad in pads:
            lines.extend(_pad_lines(pad))
            lines.append("")

        lines.append(")")

        content = "\n".join(lines) + "\n"
        mod_path.write_bytes(content.encode("utf-8"))
        logger.info(f"Created footprint: {mod_path} ({len(pads)} pads)")

        return {
            "success": True,
            "path": str(mod_path),
            "name": name,
            "pad_count": len(pads),
        }

    def create_footprints(
        self,
        footprints: List[Dict[str, Any]],
        library_path: str = "",
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        """Create several .kicad_mod footprints in one call (batch).

        Each entry is a footprint spec with the same keys as
        :meth:`create_footprint` (name, libraryPath, description, tags, pads,
        courtyard, silkscreen, fabLayer, refPosition, valuePosition, attr,
        valueText, features, overwrite). ``library_path`` and ``overwrite`` are
        the defaults for entries that omit them. A spec that fails does not stop
        the batch: its error is reported and the rest are still created.

        Returns ``{"success", "created", "created_count", "errors",
        "error_count"}``; ``success`` is True only when at least one footprint
        was created and none failed.
        """
        created: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        for index, spec in enumerate(footprints or []):
            if not isinstance(spec, dict):
                errors.append({"index": index, "error": "footprint spec must be an object"})
                continue
            name = spec.get("name")
            if not name:
                errors.append({"index": index, "error": "name is required"})
                continue
            lib = spec.get("libraryPath") or library_path
            if not lib:
                errors.append({"index": index, "name": name, "error": "libraryPath is required"})
                continue
            try:
                result = self.create_footprint(
                    library_path=lib,
                    name=name,
                    description=spec.get("description", ""),
                    tags=spec.get("tags", ""),
                    pads=spec.get("pads", []),
                    courtyard=spec.get("courtyard"),
                    silkscreen=spec.get("silkscreen"),
                    fab_layer=spec.get("fabLayer"),
                    ref_position=spec.get("refPosition"),
                    value_position=spec.get("valuePosition"),
                    features=spec.get("features"),
                    attr=spec.get("attr", ""),
                    value_text=spec.get("valueText"),
                    overwrite=bool(spec.get("overwrite", overwrite)),
                )
            except Exception as e:  # noqa: BLE001 - one bad spec must not abort the batch
                errors.append({"index": index, "name": name, "error": str(e)})
                continue
            if result.get("success"):
                created.append({"index": index, **result})
            else:
                errors.append(
                    {
                        "index": index,
                        "name": name,
                        "error": result.get("error") or result.get("message"),
                    }
                )
        return {
            "success": bool(created) and not errors,
            "created": created,
            "created_count": len(created),
            "errors": errors,
            "error_count": len(errors),
        }

    def edit_footprint_pad(
        self,
        footprint_path: str,
        pad_number: str,
        size: Optional[Dict[str, float]] = None,
        at: Optional[Dict[str, float]] = None,
        drill: Optional[Any] = None,
        shape: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Edit an existing pad in a .kicad_mod file.

        Parameters
        ----------
        footprint_path : str
            Full path to the .kicad_mod file.
        pad_number : str
            Pad number to update (e.g. "1", "2").
        size : dict or None – {"w": float, "h": float}
        at : dict or None – {"x": float, "y": float, "angle": float (opt)}
        drill : float or dict or None
        shape : str or None – "rect" | "circle" | "oval" | "roundrect"

        Returns
        -------
        dict with "success", "updated", "pad_number"
        """
        path = Path(footprint_path)
        if not path.exists():
            return {"success": False, "error": f"File not found: {footprint_path}"}

        content = path.read_text(encoding="utf-8")
        updated: List[str] = []

        # Find the pad block for pad_number and apply modifications
        # Strategy: locate "(pad "<pad_number>"" line and patch individual fields
        # We use a simple line-by-line state machine that tracks brace depth
        # to stay inside the correct pad block.

        def patch_pad_block(block: str) -> str:
            nonlocal updated
            changes = []
            if size:
                new_size = f'(size {_fmt(size["w"])} {_fmt(size["h"])})'
                block, n = re.subn(r"\(size\s+[\d.]+\s+[\d.]+\)", new_size, block)
                if n:
                    changes.append(f"size→{new_size}")
            if at:
                angle = at.get("angle", 0)
                new_at = f'(at {_fmt(at["x"])} {_fmt(at["y"])} {_fmt(angle)})'
                block, n = re.subn(r"\(at\s+[-\d.]+\s+[-\d.]+(?:\s+[-\d.]+)?\)", new_at, block)
                if n:
                    changes.append(f"at→{new_at}")
            if drill is not None:
                if isinstance(drill, (int, float)):
                    new_drill = f"(drill {_fmt(drill)})"
                else:
                    new_drill = f'(drill oval {_fmt(drill["w"])} {_fmt(drill["h"])})'
                block, n = re.subn(
                    r"\(drill(?:\s+oval)?\s+[-\d.]+(?:\s+[-\d.]+)?\)", new_drill, block
                )
                if n:
                    changes.append(f"drill→{new_drill}")
                else:
                    # Insert drill before closing paren of pad block
                    block = block.rstrip().rstrip(")") + f"\n    {new_drill}\n  )"
                    changes.append(f"drill (inserted)→{new_drill}")
            if shape:
                block, n = re.subn(
                    r'(pad\s+"[^"]*"\s+\w+\s+)\w+',
                    lambda m: str(m.group(1)) + shape,
                    block,
                    count=1,
                )
                if n:
                    changes.append(f"shape→{shape}")
            updated.extend(changes)
            return block

        # Parse blocks
        result_lines = []
        in_target_pad = False
        pad_depth = 0
        pad_block_lines: List[str] = []

        for line in content.split("\n"):
            stripped = line.strip()
            if not in_target_pad:
                # Detect start of target pad
                if re.match(rf'\(pad\s+"{re.escape(pad_number)}"\s+', stripped):
                    in_target_pad = True
                    pad_depth = paren_delta(stripped)
                    pad_block_lines = [line]
                else:
                    result_lines.append(line)
            else:
                pad_block_lines.append(line)
                pad_depth += paren_delta(stripped)
                if pad_depth <= 0:
                    # End of pad block – patch and flush
                    block = "\n".join(pad_block_lines)
                    block = patch_pad_block(block)
                    result_lines.extend(block.split("\n"))
                    in_target_pad = False
                    pad_block_lines = []

        if not updated:
            return {
                "success": False,
                "error": f'Pad "{pad_number}" not found or no changes made in {footprint_path}',
            }

        path.write_bytes("\n".join(result_lines).encode("utf-8"))
        logger.info(f"Edited pad {pad_number} in {path.name}: {updated}")

        return {
            "success": True,
            "footprint_path": str(path),
            "pad_number": pad_number,
            "updated": updated,
        }

    @staticmethod
    def _find_model_blocks(text: str) -> List[Dict[str, Any]]:
        """Return brace-balanced ``(model ...)`` blocks as {start,end,text,filename}."""
        blocks: List[Dict[str, Any]] = []
        idx = 0
        while True:
            start = text.find("(model", idx)
            if start == -1:
                break
            close = match_paren(text, start)
            if close == -1:
                break
            end = close + 1
            blk = text[start:end]
            fm = re.search(r'\(model\s+"?([^")\s]+)"?', blk)
            blocks.append(
                {"start": start, "end": end, "text": blk, "filename": fm.group(1) if fm else ""}
            )
            idx = end
        return blocks

    def add_3d_model(
        self,
        footprint_path: str,
        model_path: str,
        offset: Optional[Dict[str, float]] = None,
        scale: Optional[Dict[str, float]] = None,
        rotate: Optional[Dict[str, float]] = None,
        replace: bool = True,
    ) -> Dict[str, Any]:
        """
        Add or replace a 3D model ``(model ...)`` block in a .kicad_mod file.

        Parameters
        ----------
        footprint_path : str
            Full path to the .kicad_mod file.
        model_path : str
            Path to the 3D model (.step/.stp/.wrl). KiCad env vars such as
            ``${KIPRJMOD}`` or ``${KICAD10_3DMODEL_DIR}`` are allowed.
        offset, scale, rotate : dict or None – ``{"x":..,"y":..,"z":..}``.
            Defaults: offset 0/0/0, scale 1/1/1, rotate 0/0/0 (units: mm / deg).
        replace : bool
            If True (default), an existing model with the same filename is replaced
            (avoids duplicates). If False and the same model already exists, nothing
            is changed.
        """
        path = Path(footprint_path)
        if not path.exists():
            return {"success": False, "error": f"File not found: {footprint_path}"}

        off = offset or {}
        scl = scale or {}
        rot = rotate or {}

        model_block = (
            f'\t(model "{model_path}"\n'
            f'\t\t(offset (xyz {_fmt(off.get("x", 0))} {_fmt(off.get("y", 0))} {_fmt(off.get("z", 0))}))\n'
            f'\t\t(scale (xyz {_fmt(scl.get("x", 1))} {_fmt(scl.get("y", 1))} {_fmt(scl.get("z", 1))}))\n'
            f'\t\t(rotate (xyz {_fmt(rot.get("x", 0))} {_fmt(rot.get("y", 0))} {_fmt(rot.get("z", 0))}))\n'
            f"\t)"
        )

        content = path.read_text(encoding="utf-8")
        if "(footprint" not in content:
            return {"success": False, "error": f"Not a footprint file: {footprint_path}"}

        removed = 0
        blocks = self._find_model_blocks(content)
        same = [b for b in blocks if b["filename"] == model_path]
        if same and not replace:
            return {
                "success": True,
                "footprint_path": str(path),
                "added": False,
                "note": "Model with this filename already present (replace=false)",
            }
        # Remove matching blocks (back-to-front so offsets stay valid)
        for b in sorted(same, key=lambda x: x["start"], reverse=True):
            content = content[: b["start"]] + content[b["end"] :]
            removed += 1

        rstripped = content.rstrip()
        insert_pos = rstripped.rfind(")")
        if insert_pos == -1:
            return {"success": False, "error": "Malformed footprint (no closing paren)"}

        new_content = rstripped[:insert_pos] + model_block + "\n" + rstripped[insert_pos:] + "\n"
        path.write_bytes(new_content.encode("utf-8"))
        logger.info(f"add_3d_model: {model_path} -> {path.name} (replaced {removed})")

        return {
            "success": True,
            "footprint_path": str(path),
            "model": model_path,
            "added": True,
            "replaced": removed,
        }

    def import_3d_model(
        self,
        model_path: str,
        project_path: str,
        library_dir: Optional[str] = None,
        new_name: Optional[str] = None,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        """
        Copy a 3D model file into the project's ``*.3dshapes`` library and return
        a portable ``${KIPRJMOD}/...`` path ready for use in a footprint.

        Parameters
        ----------
        model_path : str
            Path to the source 3D model (.step/.stp/.wrl/.wings).
        project_path : str
            Path to the .kicad_pro file or the project directory. Used both to
            locate the default 3dshapes folder and to compute ${KIPRJMOD}.
        library_dir : str or None
            Target ``*.3dshapes`` directory. If relative, it is resolved against
            the project directory. Default: ``<project_dir>/<project>.3dshapes``.
        new_name : str or None
            Rename the copied file (extension kept from source if omitted).
        overwrite : bool
            Overwrite an existing destination file (default False).
        """
        src = Path(model_path)
        if not src.exists() or not src.is_file():
            return {"success": False, "error": f"Source model not found: {model_path}"}

        valid_ext = {".step", ".stp", ".wrl", ".wings", ".x3d", ".igs", ".iges"}
        if src.suffix.lower() not in valid_ext:
            return {
                "success": False,
                "error": f"Unsupported 3D model extension '{src.suffix}'. "
                f"Expected one of: {', '.join(sorted(valid_ext))}",
            }

        # Resolve project directory and name
        pp = Path(project_path)
        if pp.suffix == ".kicad_pro":
            project_dir = pp.parent
            project_name = pp.stem
        elif pp.is_dir():
            project_dir = pp
            pro = next(iter(sorted(pp.glob("*.kicad_pro"))), None)
            project_name = pro.stem if pro else pp.name
        else:
            return {
                "success": False,
                "error": f"projectPath must be a .kicad_pro file or a directory: {project_path}",
            }
        project_dir = project_dir.resolve()

        # Resolve target 3dshapes directory
        if library_dir:
            ld = Path(library_dir)
            target_dir = ld if ld.is_absolute() else (project_dir / ld)
        else:
            target_dir = project_dir / f"{project_name}.3dshapes"
        target_dir = target_dir.resolve()
        target_dir.mkdir(parents=True, exist_ok=True)

        # Destination file
        if new_name:
            dest_name = new_name if Path(new_name).suffix else new_name + src.suffix
        else:
            dest_name = src.name
        dest = target_dir / dest_name

        if dest.exists() and not overwrite and dest.resolve() != src.resolve():
            return {
                "success": False,
                "error": f"Destination already exists (use overwrite=true): {dest}",
            }

        if dest.resolve() != src.resolve():
            shutil.copy2(src, dest)

        # Compute portable ${KIPRJMOD} path
        try:
            rel = dest.resolve().relative_to(project_dir).as_posix()
            kiprjmod_path = "${KIPRJMOD}/" + rel
        except ValueError:
            # Destination is outside the project tree – fall back to absolute
            kiprjmod_path = dest.resolve().as_posix()

        logger.info(f"import_3d_model: {src} -> {dest}")
        return {
            "success": True,
            "source": str(src),
            "destination": str(dest),
            "library_dir": str(target_dir),
            "modelPath": kiprjmod_path,
            "note": "Use 'modelPath' with add_footprint_3d_model or add_component_3d_model.",
        }

    def list_footprint_libraries(self, search_paths: Optional[List[str]] = None) -> Dict[str, Any]:
        """List all .pretty libraries and their footprints."""
        from utils.kicad_roots import kicad_install_roots

        # A later directory replaces an earlier one on a library-name clash, so
        # the list runs oldest KiCad first and per-user libraries last: the newest
        # install's stock libraries win over older ones, and a user's own library
        # of the same name wins over both. The discovered install roots (registry,
        # Program Files, custom C:\KiCad\<ver>; #286) come after the fixed
        # Program Files locations, oldest first, for the same reason.
        default_paths = [
            r"C:\Program Files\KiCad\8.0\share\kicad\footprints",
            r"C:\Program Files\KiCad\9.0\share\kicad\footprints",
            r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
            *[
                str(root / "share" / "kicad" / "footprints")
                for root in reversed(kicad_install_roots())
            ],
            "/usr/share/kicad/footprints",
            "/usr/local/share/kicad/footprints",
            os.path.expanduser("~/Documents/KiCad/9.0/footprints"),
            os.path.expanduser("~/Documents/KiCad/10.0/footprints"),
        ]
        paths = search_paths or default_paths
        libraries = {}
        for base in paths:
            bp = Path(base)
            if not bp.exists():
                continue
            for pretty in sorted(bp.glob("*.pretty")):
                name = pretty.stem
                mods = sorted(p.stem for p in pretty.glob("*.kicad_mod"))
                libraries[name] = {"path": str(pretty), "count": len(mods), "footprints": mods[:20]}
        return {"success": True, "library_count": len(libraries), "libraries": libraries}

    def register_footprint_library(
        self,
        library_path: str,
        library_name: Optional[str] = None,
        description: str = "",
        scope: str = "project",
        project_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Register a .pretty library in KiCAD's fp-lib-table so KiCAD can find it.

        Parameters
        ----------
        library_path : str
            Full path to the .pretty directory.
        library_name : str or None
            Nickname for the library (default: directory stem).
        description : str
            Optional description string.
        scope : str
            "project" (writes fp-lib-table next to .kicad_pro) or
            "global"  (adds to the newest KiCad version's existing global
            fp-lib-table, e.g. kicad/10.0 under %APPDATA% or ~/.config;
            fails if KiCad has not created one yet).
        project_path : str or None
            Path to the .kicad_pro file or its directory (needed for scope="project").

        Returns
        -------
        dict with "success", "table_path", "library_name", "already_registered"
        """
        pretty = Path(library_path)
        if not pretty.suffix == ".pretty":
            pretty = pretty.with_suffix(".pretty")

        name = library_name or pretty.stem
        uri = str(pretty).replace("\\", "/")  # KiCAD prefers forward slashes

        # Resolve fp-lib-table path
        if scope == "project":
            if project_path:
                proj = Path(project_path)
                table_dir = proj if proj.is_dir() else proj.parent
            else:
                # Default: same directory as the .pretty library
                table_dir = pretty.parent
            table_path = table_dir / "fp-lib-table"
            # Portable like KiCad's own entries: ${KIPRJMOD}/... when inside the project.
            uri = project_library_uri(pretty, table_dir)
        else:  # global
            # The newest KiCad's own table (#425): only 9.0 used to be searched,
            # and with none there a 9.0 table was created, which KiCad 10 never
            # reads. See global_table_path for why a missing table is an error.
            global_table = global_table_path("footprint")
            if global_table is None:
                return {
                    "success": False,
                    "error": no_global_table_message(
                        "footprint",
                        "KiCad creates it the first time it starts, so start KiCad once "
                        "and retry, or register the library with scope='project'.",
                    ),
                }
            table_path = global_table

        # Read existing table or start fresh
        if table_path.exists():
            content = table_path.read_text(encoding="utf-8")
        else:
            content = "(fp_lib_table\n  (version 7)\n)\n"

        # Check if already registered (by name OR by uri)
        absolute_uri = str(pretty).replace("\\", "/")
        if f'(name "{name}")' in content or uri in content or absolute_uri in content:
            return {
                "success": True,
                "already_registered": True,
                "table_path": str(table_path),
                "library_name": name,
            }

        # Insert new lib entry before closing paren
        new_entry = (
            f'  (lib (name "{name}")'
            f'(type "KiCad")'
            f'(uri "{uri}")'
            f'(options "")'
            f'(descr "{_esc(description)}"))'
        )
        # Insert before the last closing paren
        content = content.rstrip()
        if content.endswith(")"):
            content = content[:-1].rstrip() + "\n" + new_entry + "\n)\n"
        else:
            content += "\n" + new_entry + "\n)\n"

        table_path.write_bytes(content.encode("utf-8"))
        logger.info(f"Registered library '{name}' in {table_path}")

        return {
            "success": True,
            "already_registered": False,
            "table_path": str(table_path),
            "library_name": name,
            "uri": uri,
        }


# ------------------------------------------------------------------ #
#  Internal helpers                                                    #
# ------------------------------------------------------------------ #


def _esc(s: str) -> str:
    """Escape a value for an S-expression double-quoted token.

    Delegates so there is one implementation: escaping quotes without
    escaping backslashes first is a no-op on exactly the values that break
    the file (#336).
    """
    return escape_sexpr_string(s)


def _new_uuid() -> str:
    import uuid

    return str(uuid.uuid4())


_DEFAULT_SMD_LAYERS = ["F.Cu", "F.Paste", "F.Mask"]
_DEFAULT_THT_LAYERS = ["*.Cu", "*.Mask"]


def _pad_lines(pad: Dict[str, Any]) -> List[str]:
    number = str(pad.get("number", "1"))
    ptype = pad.get("type", "smd").lower()  # smd | thru_hole | np_thru_hole
    shape = pad.get("shape", "rect").lower()  # rect | circle | oval | roundrect
    at = pad.get("at", {"x": 0.0, "y": 0.0})
    size = pad.get("size", {"w": 1.0, "h": 1.0})
    drill = pad.get("drill", None)
    layers = pad.get("layers", None)
    rr_ratio = pad.get("roundrect_ratio", 0.25)

    ax = _fmt(at.get("x", 0.0))
    ay = _fmt(at.get("y", 0.0))
    aangle = at.get("angle", None)
    at_str = f"(at {ax} {ay})" if aangle is None else f"(at {ax} {ay} {_fmt(aangle)})"

    sw = _fmt(size.get("w", 1.0))
    sh = _fmt(size.get("h", 1.0))

    if layers is None:
        layers = (
            _DEFAULT_THT_LAYERS if ptype in ("thru_hole", "np_thru_hole") else _DEFAULT_SMD_LAYERS
        )
    layers_str = " ".join(f'"{l}"' for l in layers)

    lines = [f'  (pad "{number}" {ptype} {shape}']
    lines.append(f"    {at_str}")
    lines.append(f"    (size {sw} {sh})")

    if drill is not None:
        if isinstance(drill, (int, float)):
            lines.append(f"    (drill {_fmt(drill)})")
        elif isinstance(drill, dict):
            dw = _fmt(drill.get("w", 1.0))
            dh = _fmt(drill.get("h", 1.0))
            lines.append(f"    (drill oval {dw} {dh})")

    lines.append(f"    (layers {layers_str})")

    if shape == "roundrect":
        lines.append(f"    (roundrect_rratio {_fmt(rr_ratio)})")

    lines.append(f'    (uuid "{_new_uuid()}")')
    lines.append(f"  )")
    return lines


def _pt(v: Any) -> tuple:
    """A point given as [x, y] or {"x": .., "y": ..} as two formatted strings."""
    if isinstance(v, dict):
        return _fmt(v.get("x", 0.0)), _fmt(v.get("y", 0.0))
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        return _fmt(v[0]), _fmt(v[1])
    return "0", "0"


def _size_pair(size: Any) -> tuple:
    """A text size as (w, h) strings; a scalar (or None) means a square."""
    if isinstance(size, dict):
        w = size.get("w", size.get("x", 1.0))
        h = size.get("h", size.get("y", w))
        return _fmt(w), _fmt(h)
    if isinstance(size, (list, tuple)) and len(size) >= 2:
        return _fmt(size[0]), _fmt(size[1])
    scalar = 1.0 if size is None else size
    return _fmt(scalar), _fmt(scalar)


def _feature_lines(feature: Dict[str, Any]) -> List[str]:
    """One geometry primitive as ``.kicad_mod`` lines.

    ``feature["type"]`` selects the primitive:

      line   – start, end                     -> fp_line
      rect   – start, end                     -> fp_rect
      circle – center, end (a point on edge)  -> fp_circle
      arc    – start, mid, end                -> fp_arc
      poly   – pts [[x, y], ...]              -> fp_poly
      text   – text, at, [size], [thickness]  -> fp_text
      pad    – a pad dict, either {"type": "pad", "padType": "smd", ...} or the
               pad object itself (type smd/thru_hole/np_thru_hole + number+size)

    Common keys: ``layer`` (default "F.Fab"), ``width`` (stroke, default 0.1)
    and, for the filled primitives, ``fill`` ("none" | "solid" | "background").
    Points accept ``[x, y]`` or ``{"x": .., "y": ..}``. An unknown type raises
    ``ValueError`` so the caller can report it (the batch records it and keeps
    going).
    """
    ftype = str(feature.get("type", "")).strip().lower()
    # A pad feature is either {"type": "pad", "padType": "smd", ...} or the pad
    # object itself, whose "type" is the electrical type (smd / thru_hole /
    # np_thru_hole) — the natural shape, since it matches the ``pads`` entries.
    _pad_types = ("smd", "thru_hole", "np_thru_hole")
    if ftype == "pad" or (ftype in _pad_types and "number" in feature and "size" in feature):
        pad = {k: v for k, v in feature.items() if k != "type"}
        pad["type"] = (
            feature.get("padType")
            or feature.get("pad_type")
            or (ftype if ftype in _pad_types else "smd")
        )
        return _pad_lines(pad) + [""]

    layer = str(feature.get("layer", "F.Fab"))
    width = _fmt(feature.get("width", 0.1))
    fill = str(feature.get("fill", "none"))
    uuid_line = f'    (uuid "{_new_uuid()}")'
    stroke = f"    (stroke (width {width}) (type default))"

    if ftype == "line":
        sx, sy = _pt(feature.get("start"))
        ex, ey = _pt(feature.get("end"))
        return [
            "  (fp_line",
            f"    (start {sx} {sy})",
            f"    (end {ex} {ey})",
            stroke,
            f'    (layer "{layer}")',
            uuid_line,
            "  )",
            "",
        ]
    if ftype == "rect":
        sx, sy = _pt(feature.get("start"))
        ex, ey = _pt(feature.get("end"))
        return [
            "  (fp_rect",
            f"    (start {sx} {sy})",
            f"    (end {ex} {ey})",
            stroke,
            f"    (fill {fill})",
            f'    (layer "{layer}")',
            uuid_line,
            "  )",
            "",
        ]
    if ftype == "circle":
        cx, cy = _pt(feature.get("center"))
        ex, ey = _pt(feature.get("end"))
        return [
            "  (fp_circle",
            f"    (center {cx} {cy})",
            f"    (end {ex} {ey})",
            stroke,
            f"    (fill {fill})",
            f'    (layer "{layer}")',
            uuid_line,
            "  )",
            "",
        ]
    if ftype == "arc":
        sx, sy = _pt(feature.get("start"))
        mx, my = _pt(feature.get("mid"))
        ex, ey = _pt(feature.get("end"))
        return [
            "  (fp_arc",
            f"    (start {sx} {sy})",
            f"    (mid {mx} {my})",
            f"    (end {ex} {ey})",
            stroke,
            f'    (layer "{layer}")',
            uuid_line,
            "  )",
            "",
        ]
    if ftype == "poly":
        pts = feature.get("pts") or []
        pts_str = " ".join(f"(xy {x} {y})" for x, y in (_pt(p) for p in pts))
        return [
            "  (fp_poly",
            f"    (pts {pts_str})",
            stroke,
            f"    (fill {fill})",
            f'    (layer "{layer}")',
            uuid_line,
            "  )",
            "",
        ]
    if ftype == "text":
        kind = str(feature.get("kind", "user"))
        text = _esc(str(feature.get("text", "")))
        ax, ay = _pt(feature.get("at"))
        angle = _fmt(feature.get("angle", 0))
        sw, sh = _size_pair(feature.get("size", 1.0))
        thickness = _fmt(feature.get("thickness", 0.15))
        parts: List[str] = []
        justify = feature.get("justify")
        if justify:
            parts.extend(justify if isinstance(justify, (list, tuple)) else [justify])
        if feature.get("mirror"):
            parts.append("mirror")
        justify_str = f" (justify {' '.join(str(p) for p in parts)})" if parts else ""
        return [
            f'  (fp_text {kind} "{text}" (at {ax} {ay} {angle})',
            f'    (layer "{layer}")',
            uuid_line,
            f"    (effects (font (size {sw} {sh}) (thickness {thickness})){justify_str})",
            "  )",
            "",
        ]
    raise ValueError(f"Unknown feature type: {ftype!r} (expected line/rect/circle/arc/poly/text/pad)")


def _rect_lines(rect: Dict[str, Any], layer: str, default_width: float = 0.05) -> List[str]:
    x1 = _fmt(rect.get("x1", -1.0))
    y1 = _fmt(rect.get("y1", -1.0))
    x2 = _fmt(rect.get("x2", 1.0))
    y2 = _fmt(rect.get("y2", 1.0))
    w = _fmt(rect.get("width", default_width))
    return [
        f"  (fp_rect",
        f"    (start {x1} {y1})",
        f"    (end {x2} {y2})",
        f"    (stroke (width {w}) (type default))",
        f"    (fill none)",
        f'    (layer "{layer}")',
        f'    (uuid "{_new_uuid()}")',
        f"  )",
        "",
    ]
