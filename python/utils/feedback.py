"""Structured, self-describing feedback for tool calls.

A failed tool reply historically carried only ``success: false`` plus a short
``message`` and ``errorDetails``. That is enough for a human reading a log, but a
model calling the tool has to guess both the cause and the remedy. This module
adds, on failure, a machine-readable ``error`` block::

    "error": {
        "code": "missing_moves",          # stable identifier
        "command": "batch_move_components",
        "summary": "...",                 # what went wrong, in one line
        "detail": "...",                  # the original message/errorDetails
        "fix": "...",                     # how to correct the next call
        "received": {...},                # compact view of what the command got
    }

plus a top-level ``hint`` mirroring ``error.fix``. It is derived from a small
registry of known failure modes keyed by a text match, so it degrades to the
original ``message`` when nothing matches. The point is that a caller (model or
human) can correct the next call without a round-trip.

Also exposes :func:`sentinel_warnings` for the stringified-JSON-null parameters
that ``kicad_interface._clean_null_sentinels`` normalizes, so the caller learns
that a value was reinterpreted.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


# code -> (summary, fix). ``fix`` may be None for cases with no clear remedy.
_KNOWN: Dict[str, Tuple[str, Optional[str]]] = {
    "missing_moves": (
        "batch_move_components needs a non-empty `moves` map or a `placements` array.",
        "Pass a non-empty `moves` object "
        "(`{\"R1\": {\"x\": 10, \"y\": 20, \"unit\": \"mm\"}}`), or omit `moves` and "
        "pass `placements` (`[{\"reference\": \"R1\", \"x\": 10, \"y\": 20}]`). An "
        "empty `moves` is read as \"no moves\"; if both are sent, only a non-empty "
        "one is used.",
    ),
    "null_sentinel": (
        "A parameter arrived as the literal string \"null\"/\"undefined\" instead of JSON null.",
        "The string was treated as \"no value\". If that was intended, no action is "
        "needed; otherwise send a real value.",
    ),
    "board_not_open": (
        "KiCad has no PCB document open, so IPC cannot read or edit the board.",
        "Open the .kicad_pcb in the KiCad PCB editor (or call open_board), then retry.",
    ),
    "board_open_in_kicad": (
        "The board is open in KiCad and edited over IPC, and this command has no IPC route.",
        "Use the IPC alternative named in the message, or save the board and close it "
        "in KiCad first.",
    ),
    "component_not_found": (
        "The reference designator does not exist on the board.",
        "Call get_component_list to see the references actually present.",
    ),
    "bad_extension": (
        "A save/open path did not end in the expected extension.",
        "Pass a real path ending in .kicad_pcb (board) or .kicad_sch (schematic).",
    ),
    "schematic_open": (
        "A schematic edit raced a schematic open in KiCad.",
        "Reload the schematic in KiCad, or close it there before editing.",
    ),
    "unknown_command": (
        "The command name is not one this server serves.",
        "Use search_tools to find the right command name.",
    ),
    "symbol_not_found": (
        "The symbol name does not exist in the resolved library.",
        "Correct the symbol name (close matches are returned in `suggestions`), or call "
        "list_symbols_in_library to see the names actually present.",
    ),
    "library_not_found": (
        "The library nickname could not be resolved to a .kicad_sym file.",
        "Check the project/global sym-lib-table (close library names are returned in "
        "`suggestions`), and pass a schematicPath so project libraries resolve.",
    ),
}

# Commands whose "not found" is about a library symbol, not a placed reference
# designator, so the generic component_not_found text would be misleading.
_SYMBOL_LOOKUP_COMMANDS = {"list_symbol_pins", "batch_list_symbol_pins"}


def classify(command: str, message: str, detail: str = "") -> Optional[str]:
    """Return a stable error code for a failure, or ``None`` if unrecognised."""
    text = f"{message} {detail}".lower()
    if "missing moves" in text:
        return "missing_moves"
    if "must have a kicad_pcb extension" in text or "must have a .kicad_pcb" in text:
        return "bad_extension"
    if "no board is loaded" in text or "no open document" in text or "no board open" in text:
        return "board_not_open"
    if "open in kicad" in text and ("no ipc route" in text or "no ipc" in text):
        return "board_open_in_kicad"
    if "unknown command" in text:
        return "unknown_command"
    if "not found" in text and command in _SYMBOL_LOOKUP_COMMANDS:
        if "symbol" not in text and "library" in text:
            return "library_not_found"
        return "symbol_not_found"
    if "component not found" in text or "not found" in text:
        return "component_not_found"
    return None


def _compact(value: Any, depth: int = 0) -> Any:
    """A short, log-safe view of a parameter value (never a huge dump)."""
    if isinstance(value, dict):
        if depth >= 1:
            return {"_type": "object", "_keys": sorted(map(str, value))[:12]}
        return {str(k): _compact(v, depth + 1) for k, v in list(value.items())[:20]}
    if isinstance(value, (list, tuple)):
        # Summarize arrays rather than expand them: the caller only needs to know
        # how many entries arrived, not their contents.
        return {"_type": "array", "_count": len(value)}
    if isinstance(value, str) and len(value) > 120:
        return value[:117] + "..."
    return value


def build_error(
    command: str,
    message: str,
    detail: str = "",
    params: Optional[Dict[str, Any]] = None,
    code: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the structured ``error`` block for a failed command."""
    resolved = code or classify(command, message, detail)
    summary, fix = _KNOWN.get(resolved, (message, None))
    block: Dict[str, Any] = {
        "code": resolved or "error",
        "command": command,
        "summary": summary or message,
        "detail": detail or message,
    }
    if fix:
        block["fix"] = fix
    if params:
        block["received"] = _compact(params)
    return block


def enrich_failure(
    result: Any, command: str, params: Optional[Dict[str, Any]] = None
) -> Any:
    """Attach ``error``/``hint`` to a failed result dict, in place, and return it.

    A success, a non-dict, or a result that already carries an ``error`` block is
    returned untouched.
    """
    if not isinstance(result, dict) or result.get("success") is not False:
        return result
    if "error" in result:
        return result
    message = str(result.get("message") or "")
    detail = str(result.get("errorDetails") or result.get("error_details") or "")
    block = build_error(command, message, detail, params)
    result["error"] = block
    if block.get("fix") and "hint" not in result:
        result["hint"] = block["fix"]
    return result


def sentinel_warnings(names: List[str]) -> List[str]:
    """Explain each parameter whose stringified JSON null was normalized to None."""
    return [
        f"Parameter '{name}' arrived as the string \"null\"/\"undefined\" "
        "(a stringified JSON null) and was treated as null / no value."
        for name in names
    ]
