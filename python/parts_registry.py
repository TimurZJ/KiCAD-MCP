"""Open parts-registry tools — Python port of the retired ``parts-registry.ts``.

Lets the AI check an open, gate-verified parts registry BEFORE generating a
custom footprint/symbol from scratch. If a verified part already exists it can
be searched, inspected, and its KiCAD files downloaded directly to disk — no
auth, no API key.

Default registry: PartReel (https://partreel.com), a CC-BY / no-auth catalog of
gate-verified KiCAD parts. Point ``PARTREEL_API_BASE`` (or
``PARTS_REGISTRY_API_BASE``) at any registry serving the same shape:

    GET <base>/parts.json        -> {"parts": [{"id", "name", ...}]}
    GET <base>/parts/<id>.json   -> {"files": {...}, "datasheet", "license", ...}

The three tools return structured dicts (``{"success": True, ...}``), the same
shape the engine returns, and are dispatched by ``mcp_server.py`` through
``call(name, params)``.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_API_BASE = "https://partreel.com/api/v1"

# ~10 minutes, matching the TypeScript cache.
PARTS_LIST_TTL_S = 10 * 60
# Refuse to buffer assets beyond this size — registry parts are KB-to-few-MB.
MAX_ASSET_BYTES = 50 * 1024 * 1024
HTTP_TIMEOUT_S = 30.0

TOOL_NAMES = ("search_parts_registry", "get_registry_part", "download_registry_part")

FORMAT_MAP: Dict[str, Dict[str, Any]] = {
    "kicad_mod": {"file_key": "footprint", "default_ext": ".kicad_mod", "allowed_exts": [".kicad_mod"]},
    "kicad_sym": {"file_key": "symbol", "default_ext": ".kicad_sym", "allowed_exts": [".kicad_sym"]},
    "step": {"file_key": "model_3d", "default_ext": ".step", "allowed_exts": [".step", ".stp", ".glb"]},
}

_EXT_RE = re.compile(r"\.[A-Za-z0-9_]+$")
_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")

_cache: Dict[str, Any] = {"fetched_at": 0.0, "base": "", "parts": []}


def api_base() -> str:
    """Base URL of the parts registry API (trailing slashes trimmed)."""
    raw = os.environ.get("PARTREEL_API_BASE") or os.environ.get("PARTS_REGISTRY_API_BASE") or DEFAULT_API_BASE
    return raw.rstrip("/")


def extra_asset_hosts() -> List[str]:
    """Extra asset hosts (comma-separated env) allowed besides the API host."""
    raw = os.environ.get("PARTS_REGISTRY_ASSET_HOSTS", "")
    return [host.strip().lower() for host in raw.split(",") if host.strip()]


def _fetch_json(url: str) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
        return json.loads(response.read().decode("utf-8"))


def get_parts_list(force: bool = False) -> List[Dict[str, Any]]:
    """Fetch (and cache) the full parts list; the cache is keyed on the API base."""
    base = api_base()
    fresh = (
        _cache["parts"]
        and _cache["base"] == base
        and (time.time() - _cache["fetched_at"]) < PARTS_LIST_TTL_S
    )
    if not force and fresh:
        return _cache["parts"]

    data = _fetch_json(f"{base}/parts.json")
    parts = data.get("parts") if isinstance(data, dict) else None
    parts = parts if isinstance(parts, list) else []
    _cache.update({"fetched_at": time.time(), "base": base, "parts": parts})
    return parts


def get_part_detail(part_id: str) -> Dict[str, Any]:
    encoded = urllib.parse.quote(str(part_id), safe="")
    detail = _fetch_json(f"{api_base()}/parts/{encoded}.json")
    return detail if isinstance(detail, dict) else {}


def _keywords_to_string(keywords: Any) -> str:
    if not keywords:
        return ""
    if isinstance(keywords, list):
        return " ".join(str(item) for item in keywords)
    return str(keywords)


def _list_has_3d(part: Dict[str, Any]) -> bool:
    return bool(part.get("model_3d") or part.get("has_3d") or (part.get("files") or {}).get("model_3d"))


def sanitize_id(part_id: str) -> str:
    return _UNSAFE_RE.sub("_", str(part_id))


def filename_for_asset(url: str, part_id: str, mapping: Dict[str, Any]) -> str:
    """Derive a filename for a downloaded asset.

    The remote basename comes from registry data, not from anything this code
    controls, so it is only kept when its extension matches the *requested*
    format — otherwise a hostile index could make a "kicad_mod" request write
    e.g. payload.ps1 or a dotfile.
    """
    try:
        base = Path(urllib.parse.urlparse(url).path).name
        match = _EXT_RE.search(base)
        extension = match.group(0).lower() if match else ""
        if extension and extension in mapping["allowed_exts"]:
            return _UNSAFE_RE.sub("_", base)
    except Exception:
        pass
    return f"{sanitize_id(part_id)}{mapping['default_ext']}"


def asset_url_allowed(url: str, base: Optional[str] = None) -> bool:
    """Whether a download URL may be followed.

    Only the API host, a subdomain of it (PartReel serves assets from
    assets.partreel.com while the API lives on partreel.com), or a host
    explicitly allow-listed via PARTS_REGISTRY_ASSET_HOSTS. This keeps a hostile
    or compromised index from redirecting downloads to an arbitrary host.
    """
    api = urllib.parse.urlparse(base or api_base())
    asset = urllib.parse.urlparse(url)
    if not asset.scheme or not asset.hostname:
        return False
    if asset.scheme != "https" and asset.scheme != api.scheme:
        return False
    host = asset.hostname.lower()
    api_host = (api.hostname or "").lower()
    if host == api_host or host.endswith(f".{api_host}"):
        return True
    return host in extra_asset_hosts()


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": "*/*"})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
        declared = int(response.headers.get("content-length") or 0)
        if declared > MAX_ASSET_BYTES:
            raise ValueError(f"Asset too large ({declared} bytes > {MAX_ASSET_BYTES} cap) for {url}")
        payload = response.read(MAX_ASSET_BYTES + 1)
    if len(payload) > MAX_ASSET_BYTES:
        raise ValueError(f"Asset too large ({len(payload)} bytes > {MAX_ASSET_BYTES} cap) for {url}")
    return payload


# --------------------------------------------------------------------------- #
# tools
# --------------------------------------------------------------------------- #


def search_parts_registry(params: Dict[str, Any]) -> Dict[str, Any]:
    query = str(params.get("query") or "").lower()
    category = params.get("category")
    try:
        limit = int(params.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    category_text = str(category).lower() if category else None

    parts = get_parts_list()
    matches: List[Dict[str, Any]] = []
    for part in parts:
        if category_text:
            in_category = category_text in str(part.get("category") or "").lower() or category_text in str(
                part.get("family") or ""
            ).lower()
            if not in_category:
                continue
        haystack = " ".join(
            [
                str(part.get("name") or ""),
                _keywords_to_string(part.get("keywords")),
                str(part.get("family") or ""),
                str(part.get("manufacturer") or ""),
            ]
        ).lower()
        if query in haystack:
            matches.append(part)

    shown = matches[: max(limit, 0)]
    return {
        "success": True,
        "query": params.get("query", ""),
        "category": category,
        "searched": len(parts),
        "registry": api_base(),
        "count": len(matches),
        "shown": len(shown),
        "parts": [
            {
                "id": part.get("id"),
                "name": part.get("name") or part.get("id"),
                "category": part.get("category") or part.get("family"),
                "manufacturer": part.get("manufacturer"),
                "pins": part.get("pins"),
                "verified": bool(part.get("verified")),
                "has_3d": _list_has_3d(part),
                "page": part.get("page"),
                "api": part.get("api"),
            }
            for part in shown
        ],
        "hint": "get_registry_part <id> for details, then download_registry_part to save files.",
    }


def get_registry_part(params: Dict[str, Any]) -> Dict[str, Any]:
    part_id = params.get("id")
    if not part_id:
        return {"success": False, "message": "id is required"}
    detail = get_part_detail(str(part_id))
    return {
        "success": True,
        "registry": api_base(),
        "id": detail.get("id") or part_id,
        "name": detail.get("name"),
        "description": detail.get("description"),
        "license": detail.get("license") or "unknown",
        "datasheet": detail.get("datasheet"),
        "files": detail.get("files") or {},
        "provenance": detail.get("provenance") or {},
        "parameters": detail.get("parameters") or {},
    }


def download_registry_part(params: Dict[str, Any]) -> Dict[str, Any]:
    part_id = params.get("id")
    fmt = params.get("format")
    dest_dir = params.get("dest_dir")
    if not part_id or not fmt or not dest_dir:
        return {"success": False, "message": "id, format and dest_dir are required"}
    mapping = FORMAT_MAP.get(str(fmt))
    if mapping is None:
        return {
            "success": False,
            "message": f"Unknown format '{fmt}'; use one of: {', '.join(FORMAT_MAP)}",
        }

    destination = Path(str(dest_dir)).expanduser()
    if not destination.is_dir():
        return {
            "success": False,
            "message": f"Destination directory does not exist or is not a directory: {dest_dir}",
        }

    detail = get_part_detail(str(part_id))
    files = detail.get("files") or {}
    url = files.get(mapping["file_key"])
    if not url:
        available = ", ".join(files) or "none"
        return {
            "success": False,
            "message": (
                f'No "{fmt}" file (files.{mapping["file_key"]}) available for "{part_id}". '
                f"Available files: {available}."
            ),
        }
    if not asset_url_allowed(url):
        return {
            "success": False,
            "message": (
                f"Refusing to download from {url}: its host is not the registry API host "
                f"({api_base()}) or a subdomain of it. If your registry intentionally serves "
                "assets from another host, allow it via PARTS_REGISTRY_ASSET_HOSTS."
            ),
        }

    payload = _download(url)
    filename = filename_for_asset(url, str(part_id), mapping)
    saved_path = destination / filename
    saved_path.write_bytes(payload)
    return {
        "success": True,
        "id": part_id,
        "format": fmt,
        "source": url,
        "savedPath": str(saved_path),
        "bytes": len(payload),
        "license": detail.get("license"),
    }


_TOOLS = {
    "search_parts_registry": search_parts_registry,
    "get_registry_part": get_registry_part,
    "download_registry_part": download_registry_part,
}


def call(name: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """Dispatch one parts-registry tool; network failures become success=False."""
    handler = _TOOLS[name]
    try:
        return handler(params or {})
    except urllib.error.HTTPError as exc:
        return {"success": False, "message": f"HTTP {exc.code} {exc.reason} ({api_base()})"}
    except urllib.error.URLError as exc:
        return {"success": False, "message": f"Registry unreachable ({api_base()}): {exc.reason}"}
    except Exception as exc:  # noqa: BLE001 - surfaced to the client
        return {"success": False, "message": f"{type(exc).__name__}: {exc}"}
