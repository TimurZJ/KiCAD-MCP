"""
KiPart-backed symbol creation.

Builds a KiCad symbol library (.kicad_sym) from a CSV pin list by driving the
KiPart command-line utility (https://github.com/devbisme/KiPart). The CSV is
the format KiPart documents: an optional part-name row, optional ``Property:``
rows, a ``Pin,Name,...`` header row, then one pin per row (columns Pin, Name and
the optional Unit, Side, Type, Style, Hidden). See kipart_man.txt for the full
grammar and the per-flag meaning.

Tools:
  - create_symbol_from_csv: run kipart on a CSV pin list -> .kicad_sym

KiPart is a pip package (``kipart``). When it is not installed the tool returns
a success=False result that names the missing dependency and how to install it,
rather than raising. Only the requested output path is written; the input CSV is
read (or written to a private temp file) and never modified. Arguments are passed
as an argv list -- never through a shell -- so a CSV path with spaces or shell
metacharacters is safe.
"""

from __future__ import annotations

import importlib.util
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("kicad_interface")

# A hung kipart run must not wedge the server.
_KIPART_TIMEOUT_SECONDS = 120

# Boolean tool parameter -> kipart switch (kipart_man.txt "options").
_BOOL_FLAGS = (
    ("merge", "-m"),
    ("overwrite", "-w"),
    ("oneSymbol", "-1"),
    ("reverse", "-r"),
    ("ccw", "--ccw"),
    ("scrunch", "--scrunch"),
    ("bundle", "-b"),
    ("hidePinNum", "--hide-pin-num"),
)

# Enumerated tool parameter -> (kipart switch, allowed values). An out-of-range
# value is dropped rather than passed on (kipart would abort on a bad choice).
_ENUM_FLAGS = (
    ("sort", "-s", {"row", "num", "name"}),
    ("side", "--side", {"left", "right", "top", "bottom"}),
    ("bundleStyle", "--bundle-style", {"none", "count", "range"}),
    ("justify", "-j", {"left", "center", "right"}),
)

# Free-form tool parameter -> kipart switch (any non-empty string is passed).
_VALUE_FLAGS = (
    ("type", "--type"),
    ("style", "--style"),
    ("push", "--push"),
    ("altDelimiter", "-a"),
)

# Top-level symbol names in a .kicad_sym, excluding the Name_<unit>_<style>
# shards KiPart writes per unit (same shape as commands/symbol_pins.py).
_LIB_SYMBOL_RE = re.compile(r'^\s*\(symbol "([^"_][^"]*)"', re.MULTILINE)
_SUB_SYMBOL_RE = re.compile(r"_\d+_\d+$")


def kipart_missing_message() -> str:
    """Actionable message for a missing KiPart install."""
    return (
        "KiPart is not installed, so create_symbol_from_csv cannot run. "
        "Install it with 'pip install kipart' (it is a runtime dependency; "
        "requirements.txt lists it and generate_requirements.sh installs it "
        "into the project venv)."
    )


def _kipart_command() -> Optional[List[str]]:
    """argv prefix that runs kipart, or None when it cannot be found.

    Prefers the ``kipart`` console script on PATH; then the one beside the
    running interpreter (the project venv the server itself runs from); then the
    module, for installs that ship a ``kipart.__main__``.
    """
    exe = shutil.which("kipart")
    if exe:
        return [exe]
    sibling = shutil.which("kipart", path=str(Path(sys.executable).parent))
    if sibling:
        return [sibling]
    if importlib.util.find_spec("kipart") is not None:
        return [sys.executable, "-m", "kipart"]
    return None


def _build_args(params: Dict[str, Any], input_path: Path, output_path: Path) -> List[str]:
    """The kipart arguments for one CSV -> .kicad_sym run."""
    args: List[str] = ["-o", str(output_path)]
    for key, flag in _BOOL_FLAGS:
        if params.get(key):
            args.append(flag)
    for key, flag, allowed in _ENUM_FLAGS:
        value = params.get(key)
        if value in allowed:
            args += [flag, str(value)]
    for key, flag in _VALUE_FLAGS:
        value = params.get(key)
        if value not in (None, ""):
            args += [flag, str(value)]
    args.append(str(input_path))
    return args


def _library_symbol_names(path: Path) -> List[str]:
    """Top-level symbol names in a .kicad_sym (no unit/body-style shards)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    return [n for n in _LIB_SYMBOL_RE.findall(text) if not _SUB_SYMBOL_RE.search(n)]


def create_symbol_from_csv(params: Dict[str, Any]) -> Dict[str, Any]:
    """Build a .kicad_sym from a CSV pin list with KiPart.

    Parameters (via ``params``)
    ---------------------------
    csvPath : str
        Path to the input CSV pin list (mutually exclusive with ``csvText``).
    csvText : str
        Inline CSV pin-list text (mutually exclusive with ``csvPath``).
    outputPath : str
        The .kicad_sym library to write (required; must end in ``.kicad_sym``).
    merge, overwrite, oneSymbol, reverse, ccw, scrunch, bundle, hidePinNum : bool
        kipart switches ``-m -w -1 -r --ccw --scrunch -b --hide-pin-num``.
    sort : {"row", "num", "name"}
        Pin order (``-s``).
    side : {"left", "right", "top", "bottom"}
        Default side for pins without one (``--side``).
    bundleStyle : {"none", "count", "range"}
        What a bundled net name gets appended (``--bundle-style``).
    justify : {"left", "center", "right"}
        Justification of visible properties (``-j``).
    type, style, push, altDelimiter
        Default pin type/style, pin-group position and alternate-name delimiter.

    Returns
    -------
    dict
        ``success`` plus ``outputPath``, ``symbolCount`` and ``symbols`` on
        success, or ``success=False`` with ``message`` / ``errorDetails``.
    """
    csv_path = params.get("csvPath")
    csv_text = params.get("csvText")
    output_path = params.get("outputPath")

    if bool(csv_path) == bool(csv_text):
        return {"success": False, "message": "Provide exactly one of csvPath or csvText"}
    if not output_path:
        return {"success": False, "message": "outputPath is required"}

    out = Path(str(output_path)).expanduser()
    if out.suffix.lower() != ".kicad_sym":
        return {
            "success": False,
            "message": "outputPath must end in .kicad_sym",
            "errorDetails": f"got {out.name!r}",
        }
    if not out.parent.exists():
        return {
            "success": False,
            "message": f"Output directory does not exist: {out.parent}",
        }

    command = _kipart_command()
    if command is None:
        return {"success": False, "message": kipart_missing_message()}

    temp_dir: Optional[str] = None
    try:
        if csv_path:
            src = Path(str(csv_path)).expanduser()
            if not src.is_file():
                return {"success": False, "message": f"CSV file not found: {src}"}
            input_path = src
        else:
            temp_dir = tempfile.mkdtemp(prefix="kipart_")
            input_path = Path(temp_dir) / "pins.csv"
            input_path.write_text(str(csv_text), encoding="utf-8")

        argv = command + _build_args(params, input_path, out)
        logger.info("Running: %s", " ".join(argv))
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=_KIPART_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            return {
                "success": False,
                "message": f"kipart failed (exit {result.returncode})",
                "errorDetails": (result.stderr or result.stdout or "").strip(),
            }
        if not out.exists():
            return {
                "success": False,
                "message": "kipart reported success but wrote no library",
                "errorDetails": (result.stdout or "").strip(),
            }

        symbols = _library_symbol_names(out)
        return {
            "success": True,
            "outputPath": str(out),
            "symbolCount": len(symbols),
            "symbols": symbols,
            "message": f"Created {len(symbols)} symbol(s) in {out}",
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "message": f"kipart timed out after {_KIPART_TIMEOUT_SECONDS} seconds",
        }
    except FileNotFoundError as e:  # kipart vanished between the check and the run
        return {"success": False, "message": kipart_missing_message(), "errorDetails": str(e)}
    except Exception as e:  # pragma: no cover - defensive
        logger.error("create_symbol_from_csv error: %s", e)
        return {
            "success": False,
            "message": f"create_symbol_from_csv failed: {e}",
            "errorDetails": traceback.format_exc(),
        }
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
