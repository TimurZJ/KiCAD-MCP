"""Every declared tool parameter must reach a handler that reads it.

Three schema/handler slips of the same shape reached users in one month:
``modify_trace`` declared ``traceUuid`` and read ``uuid`` (#403), ``add_net``
declared ``netClass`` and read ``class``, and #392 found five more in the
JSON-RPC schema. Each one is a tool that advertises a parameter and then
ignores it -- silently when the parameter is optional, with a misleading
"missing X" error when it is required. Nothing failed in CI because every
per-tool test calls the handler with the key the handler happens to read.

The schema layer checked here is ``python/schemas/tool_schemas.py`` -- what the
standalone JSON-RPC path's ``tools/list`` returns. (The TypeScript/zod layer
was retired with the rest of the Node front end.)

A parameter counts as read when its name appears as a string literal in the
handler's source or in any callee the handler forwards ``params`` to (a few
levels deep), or as a parameter of such a callee. That is deliberately loose:
a false "read" costs a missed bug, a false "unread" would be noise that makes
people stop trusting the test.

Measuring found pre-existing cases, so this is a RATCHET, not a clean gate:
the known set below is frozen and any NEW omission fails. An entry that is
fixed must be removed from the list, which the test also enforces. The frozen
entries are tracked in #407. Do not add to a list to make CI pass; fix the
handler (read the schema's name, keep the old key for existing callers) or
fix the schema.
"""

from __future__ import annotations

import inspect
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        os.environ.get("KICAD_USE_REAL_PCBNEW") == "1",
        reason="source-level check targets the stubbed-pcbnew unit environment",
    ),
]

# --- frozen baselines (#407) -------------------------------------------------

# tool_schemas.py property names the Python handler never reads.
KNOWN_JSONRPC_UNREAD: Dict[str, Set[str]] = {
    "add_schematic_component": {"symbol"},
    "align_components": {"direction"},
    "duplicate_component": {"offsetX", "offsetY", "sourceReference"},
    "place_component_array": {"footprint", "startNumber", "startX", "startY"},
    "route_trace": {"netName", "points"},
}

# --- Python side -------------------------------------------------------------

_LITERAL = re.compile(r"[\"'](\w+)[\"']")
_FORWARD = re.compile(r"((?:self\.)?[A-Za-z_][\w.]*)\(\s*(?:[^()]*?,\s*)?\*{0,2}\w*params\w*\b")
_BUILTINS = {
    "isinstance",
    "dict",
    "list",
    "str",
    "int",
    "float",
    "print",
    "len",
    "bool",
    "type",
    "repr",
    "set",
    "tuple",
    "sorted",
    "getattr",
    "hasattr",
}


def handler_vocabulary(fn: Callable, depth: int = 0, seen: Optional[Set] = None) -> Set[str]:
    """String literals and parameter names in ``fn`` and in callees it forwards params to."""
    seen = set() if seen is None else seen
    try:
        src = inspect.getsource(fn)
    except (OSError, TypeError):
        return set()
    vocab = set(_LITERAL.findall(src))
    try:
        vocab |= set(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        pass
    if depth >= 5:
        return vocab
    owner = getattr(fn, "__self__", None)
    func = getattr(fn, "__func__", fn)
    namespace = getattr(func, "__globals__", {}) or {}
    for m in _FORWARD.finditer(src):
        target = m.group(1)
        if target.split(".")[-1] in _BUILTINS:
            continue
        obj: Any = None
        try:
            parts = target.split(".")
            if parts[0] == "self":
                obj = owner
                parts = parts[1:]
            else:
                obj = namespace.get(parts[0])
                parts = parts[1:]
            for part in parts:
                obj = getattr(obj, part)
        except AttributeError:
            obj = None
        if obj is None or not callable(obj) or inspect.isclass(obj):
            continue
        key = getattr(obj, "__qualname__", None) or id(obj)
        if key in seen:
            continue
        seen.add(key)
        vocab |= handler_vocabulary(obj, depth + 1, seen)
    return vocab


# --- fixtures ----------------------------------------------------------------


@pytest.fixture(scope="module")
def routes() -> Dict[str, Callable]:
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        return KiCADInterface().command_routes


@pytest.fixture(scope="module")
def vocabulary(routes) -> Callable[[str], Set[str]]:
    cache: Dict[str, Set[str]] = {}

    def lookup(name: str) -> Set[str]:
        if name not in cache:
            cache[name] = handler_vocabulary(routes[name])
        return cache[name]

    return lookup


def _ratchet(found: Dict[str, Set[str]], known: Dict[str, Set[str]], what: str) -> None:
    new = {t: sorted(v - known.get(t, set())) for t, v in found.items() if v - known.get(t, set())}
    stale = {
        t: sorted(v - found.get(t, set())) for t, v in known.items() if v - found.get(t, set())
    }
    assert not new, (
        f"NEW {what}: {new}. The handler never reads these declared parameter "
        "names. Make the handler read the schema's name (keep the old key for "
        "existing callers) or fix the schema; do not extend the known list."
    )
    assert not stale, f"{what} now read; remove from the known list: {stale}"


# --- tests -------------------------------------------------------------------


def test_jsonrpc_schema_parameters_are_read_by_their_handlers(routes, vocabulary) -> None:
    from schemas.tool_schemas import TOOL_SCHEMAS

    assert len(TOOL_SCHEMAS) >= 100
    found: Dict[str, Set[str]] = {}
    for name, schema in sorted(TOOL_SCHEMAS.items()):
        if name not in routes:
            continue
        props = schema.get("inputSchema", {}).get("properties", {})
        missing = {p for p in props if p not in vocabulary(name)}
        if missing:
            found[name] = missing
    _ratchet(found, KNOWN_JSONRPC_UNREAD, "JSON-RPC schema parameters never read")
