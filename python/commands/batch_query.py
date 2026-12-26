"""Universal batch post-processing for read instruments (PCB *and* schematic).

This is the single home for the shared "batch" options and args, so a query tool
behaves the same whether it is answering from a ``.kicad_pcb`` (SWIG/IPC) or a
``.kicad_sch`` (kicad-skip).  Both domains hand it a list of plain row dicts and
the raw ``params``; it applies, in order:

    filter          referencePrefix / referencePattern / libId / value /
                    footprint, plus any other field name as a substring glob
    sortBy /        ordering by a field (position sorts by x, then y)
    descending
    uniqueBy        "make unique by some key" — drop duplicate rows by a field
                    name, a list of field names (composite key), or the whole row
                    when ``unique=true``.  The universal de-duplicator the PCB
                    pad explosion and the schematic component list both use.
    select /        field projection ("only coords", "only references", ...)
    fields
    limit /         slice and/or return only the match count
    countOnly

Nothing here imports pcbnew, kicad-skip or kipy: it operates on row dicts only,
so it is safe for tests and for both backends, and it is deliberately free of
any board/schematic knowledge.
"""

from __future__ import annotations

import fnmatch
import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

# A unique key selector: a field name, several field names, a callable on a row,
# or None/True meaning "the whole row".
KeySelector = Union[str, Sequence[str], Callable[[Dict[str, Any]], Any], None, bool]

# Filter aliases -> the row field they inspect.  ``referencePrefix`` and
# ``referencePattern`` both read ``reference`` but match differently (see
# :func:`row_matches`); the rest read their own field.
_FILTER_ALIASES = {
    "referencePrefix": "reference",
    "referencePattern": "reference",
    "libId": "libId",
    "value": "value",
    "footprint": "footprint",
}


def _canonical(value: Any) -> str:
    """A hashable, order-insensitive representation of a row/field value."""
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


def resolve_select(
    params: Dict[str, Any], all_fields: Sequence[str]
) -> Tuple[Optional[set], Optional[str]]:
    """Resolve the ``select``/``fields``/``include`` projection.

    Returns ``(select_set, error)``.  ``select_set`` is ``None`` for "full
    record"; a non-empty set otherwise.  An unknown field name is an error.
    """
    select = params.get("select") or params.get("fields") or params.get("include")
    if isinstance(select, str):
        select = [select]
    if not select:
        return None, None
    select_set = set(select)
    unknown = sorted(select_set - set(all_fields))
    if unknown:
        return None, (
            f"Unknown select field(s): {unknown}; valid fields: {list(all_fields)}"
        )
    return select_set, None


def project(row: Dict[str, Any], select_set: Optional[set]) -> Dict[str, Any]:
    """Keep only the requested fields (``None`` -> unchanged)."""
    if select_set is None:
        return row
    return {k: v for k, v in row.items() if k in select_set}


def row_matches(row: Dict[str, Any], filters: Optional[Dict[str, Any]]) -> bool:
    """Whether one row satisfies every filter.

    * ``referencePrefix``  startswith on ``reference`` ("C" -> every cap)
    * ``referencePattern`` glob on ``reference`` ("U*", "U?", "C_LDO*")
    * ``libId``            case-insensitive substring on the library id
    * ``value``            case-insensitive glob on the value ("10u*")
    * ``footprint``        case-insensitive substring on the footprint
    * any other key        case-insensitive substring on that field
    """
    if not filters:
        return True
    for key, pattern in filters.items():
        if pattern in (None, "", [], {}):
            continue
        field = _FILTER_ALIASES.get(key, key)
        value = row.get(field)
        if value is None:
            return False
        text = str(value)
        if key == "referencePrefix":
            if not text.startswith(str(pattern)):
                return False
        elif key == "referencePattern":
            if not fnmatch.fnmatchcase(text, str(pattern)):
                return False
        elif key in ("value",):
            if not fnmatch.fnmatchcase(text.lower(), str(pattern).lower()):
                return False
        else:
            if str(pattern).lower() not in text.lower():
                return False
    return True


def apply_filters(
    rows: List[Dict[str, Any]], filters: Optional[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    if not filters:
        return rows
    return [r for r in rows if row_matches(r, filters)]


def sort_rows(
    rows: List[Dict[str, Any]], sort_by: Optional[str], descending: bool = False
) -> List[Dict[str, Any]]:
    """Order rows by a field; a dict value (position) sorts by x then y."""
    if not sort_by:
        return rows

    def _key(row: Dict[str, Any]):
        v = row.get(sort_by)
        if isinstance(v, dict):
            return (float(v.get("x", 0.0)), float(v.get("y", 0.0)))
        return str(v) if v is not None else ""

    try:
        return sorted(rows, key=_key, reverse=descending)
    except TypeError:
        return sorted(rows, key=lambda r: str(r.get(sort_by, "")), reverse=descending)


def make_key(unique_by: KeySelector) -> Callable[[Dict[str, Any]], Any]:
    """Build the de-duplication key function for :func:`unique_rows`."""
    if unique_by is None or unique_by is True:
        return _canonical
    if callable(unique_by):
        return unique_by
    names = [unique_by] if isinstance(unique_by, str) else list(unique_by)

    def _key(row: Dict[str, Any]):
        return tuple(_canonical(row.get(name)) for name in names)

    return _key


def unique_rows(
    rows: List[Dict[str, Any]], unique_by: KeySelector = None
) -> List[Dict[str, Any]]:
    """Make rows unique by a key (the universal de-duplicator).

    ``unique_by`` may be:
      * ``None`` / ``False``  -> no de-duplication (return unchanged)
      * ``True``              -> de-duplicate identical rows (whole-row key)
      * a field name          -> one row per distinct value of that field
      * a list of field names -> one row per distinct composite key
      * a callable            -> custom key function on a row

    Order is preserved; the first occurrence of a key wins.
    """
    if unique_by is None or unique_by is False:
        return rows
    key_fn = make_key(unique_by)
    seen = set()
    out: List[Dict[str, Any]] = []
    for row in rows:
        k = key_fn(row)
        if k in seen:
            continue
        seen.add(k)
        out.append(row)
    return out


def apply_query(
    rows: List[Dict[str, Any]],
    params: Dict[str, Any],
    all_fields: Optional[Sequence[str]] = None,
    default_unique: KeySelector = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Run the full batch pipeline over ``rows`` and return a result envelope.

    Returns ``(result, error)``.  ``result`` carries ``rows``/``count``/``total``
    and ``countOnly``; the caller decides how to name the row list in its reply
    (``components``, ``pads``, ...).  ``error`` is a ready-to-return failure
    envelope when ``select`` or ``sortBy`` names an unknown field.
    """
    fields = list(all_fields or [])

    # Filters: an explicit ``filter`` object wins; also accept the aliases at
    # the top level so both calling conventions work.
    filters: Dict[str, Any] = dict(params.get("filter") or {})
    for alias in _FILTER_ALIASES:
        if params.get(alias) and alias not in filters:
            filters[alias] = params[alias]

    filtered = apply_filters(rows, filters)
    total = len(filtered)

    sort_by = params.get("sortBy")
    if sort_by and fields and sort_by not in fields:
        return None, {
            "success": False,
            "message": f"Unknown sortBy '{sort_by}'; valid fields: {fields}",
        }
    ordered = sort_rows(filtered, sort_by, bool(params.get("descending", False)))

    unique_by = params.get("uniqueBy")
    if unique_by is None and params.get("unique"):
        unique_by = default_unique if default_unique is not None else True
    deduped = unique_rows(ordered, unique_by)

    select_set, error = resolve_select(params, fields)
    if error:
        return None, {"success": False, "message": error}
    projected = [project(r, select_set) for r in deduped]

    limit = params.get("limit")
    if isinstance(limit, int) and limit >= 0:
        projected = projected[:limit]

    return (
        {
            "rows": projected,
            "count": len(projected),
            "total": total,
            "countOnly": bool(params.get("countOnly", False)),
        },
        None,
    )


__all__ = [
    "resolve_select",
    "project",
    "row_matches",
    "apply_filters",
    "sort_rows",
    "make_key",
    "unique_rows",
    "apply_query",
]
