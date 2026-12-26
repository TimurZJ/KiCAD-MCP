#!/usr/bin/env python3
"""KiCAD MCP agent-config helper.

Locates the ``kicad`` MCP server entry inside the agent configuration files that
live on this machine (the *gigacode* and *sourcecraft* directories, plus Claude
Desktop and Cline), reports entries left behind when the repository was moved,
and rewrites them in place.

This module owns every read/merge/write of a client configuration file. The
client-configuration half of ``setup-linux.sh`` was moved here: the shell script
now only detects KiCad's Python and then delegates to this helper
(``merge`` / ``update`` / ``find``).

Repository layout assumptions (both are derived from this file's location, so
the script keeps working wherever the checkout lives):

    <repo>/scripts/agent_config_helper.py   <- this file
    <repo>/python/mcp_server.py             <- the MCP server entry point

Subcommands
-----------
    find      Locate config files and print the kicad entry and its staleness.
    verify    Exit non-zero when any kicad entry points outside this checkout.
    update    Rewrite stale paths so they point at this checkout (with backup).
    merge     Add or refresh the kicad entry for one client (with backup).
    detect    Detect an interpreter that can import ``pcbnew`` (information).

Every write is preceded by a timestamped ``.bak`` copy and defaults to a dry run
unless ``--apply`` is given, so nothing is modified by accident.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

# <repo>/scripts/agent_config_helper.py -> <repo>
REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_SCRIPT = REPO_ROOT / "python" / "mcp_server.py"
NODE_ENTRY = REPO_ROOT / "dist" / "index.js"
REPO_DIR_NAME = "KiCAD-MCP-Server"
SERVER_NAME = "kicad"

HOME = Path.home()


def xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", str(HOME / ".config")))


def gigacode_dir() -> Path:
    """The gigacode agent directory (``~/.gigacode_vsc``)."""
    return Path(os.environ.get("GIGACODE_DIR", str(HOME / ".gigacode_vsc")))


def sourcecraft_dir() -> Path:
    """The sourcecraft agent directory under VS Code's global storage."""
    override = os.environ.get("SOURCECRAFT_DIR")
    if override:
        return Path(override)
    return (
        xdg_config_home()
        / "Code"
        / "User"
        / "globalStorage"
        / "yandex-cloud.sourcecraft-code-assist"
    )


# client name -> default configuration file
CLIENT_CONFIGS: Dict[str, Path] = {
    "gigacode": gigacode_dir() / "config" / "gigacode.json",
    "sourcecraft": sourcecraft_dir() / "settings" / "mcp_settings.json",
    "claude": xdg_config_home() / "Claude" / "claude_desktop_config.json",
    "cline": xdg_config_home()
    / "Code"
    / "User"
    / "globalStorage"
    / "saoudrizwan.claude-dev"
    / "settings"
    / "cline_mcp_settings.json",
}

# Directories searched by ``--dir``/``find`` in addition to the known files.
SEARCH_DIRS: Dict[str, Path] = {
    "gigacode": gigacode_dir(),
    "sourcecraft": sourcecraft_dir(),
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def log(msg: str = "") -> None:
    print(msg)


def warn(msg: str) -> None:
    print(f"WARNING: {msg}", file=sys.stderr)


def error(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        error(f"cannot read {path}: {exc}")
        return None
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        error(f"{path} is not valid JSON: {exc}")
        return None
    if not isinstance(data, dict):
        error(f"{path} root is not a JSON object")
        return None
    return data


def backup(path: Path) -> Optional[Path]:
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, bak)
    return bak


def write_json(path: Path, data: Dict[str, Any], do_backup: bool = True) -> Optional[Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    bak = backup(path) if do_backup else None
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return bak


# ---------------------------------------------------------------------------
# Entry discovery / rewriting
# ---------------------------------------------------------------------------

# Sections that can hold MCP server entries, in priority order.
_ENTRY_SECTIONS = ("mcpServers", "mcp")


def find_entry(data: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Return ``(section_key, entry)`` for the kicad server, or None."""
    for section in _ENTRY_SECTIONS:
        container = data.get(section)
        if isinstance(container, dict) and isinstance(container.get(SERVER_NAME), dict):
            return section, container[SERVER_NAME]
    return None


def remap_repo_path(value: str, new_root: Path) -> str:
    """Point a repository-relative path at ``new_root``.

    Any path that names the checkout directory is re-rooted: everything up to
    and including the last ``KiCAD-MCP-Server`` component is replaced, the tail
    is kept. Non-repository strings are returned unchanged.
    """
    if REPO_DIR_NAME not in value:
        return value
    idx = value.rfind(REPO_DIR_NAME)
    tail = value[idx + len(REPO_DIR_NAME):]
    return str(new_root) + tail


def remap(value: Any, new_root: Path) -> Any:
    """Recursively re-root every repository path inside ``value``."""
    if isinstance(value, str):
        return remap_repo_path(value, new_root)
    if isinstance(value, list):
        return [remap(item, new_root) for item in value]
    if isinstance(value, dict):
        return {key: remap(item, new_root) for key, item in value.items()}
    return value


def is_stale(entry: Dict[str, Any], root: Path) -> bool:
    """True when the entry names the checkout but not ``root``."""
    return remap(entry, root) != entry


def collect_paths(entry: Dict[str, Any]) -> List[str]:
    """Every string in the entry that references the repository checkout."""
    found: List[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str):
            if REPO_DIR_NAME in value:
                found.append(value)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)

    walk(entry)
    return found


def ini_venv_python() -> Optional[str]:
    """Interpreter from ``venv_dir`` in requirements.ini, when it exists."""
    ini = REPO_ROOT / "requirements.ini"
    if not ini.exists():
        return None
    try:
        text = ini.read_text(encoding="utf-8")
    except OSError:
        return None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() != "venv_dir":
            continue
        value = value.strip().strip('"').strip("'")
        if value.startswith("~"):
            value = str(HOME) + value[1:]
        for name in ("python", "python3"):
            candidate = Path(value) / "bin" / name
            if candidate.exists():
                return str(candidate)
    return None


def venv_python() -> str:
    """Best interpreter to run the server.

    Preference order: ``venv_dir`` from requirements.ini (the shared venv for
    this system), then a repo-local venv, then this interpreter.
    """
    configured = ini_venv_python()
    if configured:
        return configured
    for candidate in (
        REPO_ROOT / ".venv" / "bin" / "python",
        REPO_ROOT / ".venv" / "bin" / "python3",
        REPO_ROOT / "venv" / "bin" / "python",
        REPO_ROOT / "venv" / "bin" / "python3",
    ):
        if candidate.exists():
            return str(candidate)
    return sys.executable


def build_entry(client: str, python_exe: str, transport: str, name: str) -> Dict[str, Any]:
    """Build a fresh kicad entry in the shape the client expects."""
    if transport == "node":
        command_argv = ["node", str(NODE_ENTRY)]
        cwd = str(REPO_ROOT)
    else:
        command_argv = [python_exe, str(SERVER_SCRIPT)]
        cwd = str(REPO_ROOT)

    if client == "gigacode":
        # gigacode's [mcp] section uses a single argv list and "environment".
        return {"type": "local", "command": command_argv}
    # sourcecraft / claude / cline use the mcpServers shape.
    return {
        "disabled": False,
        "type": "stdio",
        "command": command_argv[0],
        "args": command_argv[1:],
        "cwd": cwd,
    }


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def iter_targets(clients: Iterable[str], extra_dirs: Iterable[Path]) -> List[Tuple[str, Path]]:
    """Resolve the config files to inspect."""
    targets: List[Tuple[str, Path]] = []
    for client in clients:
        path = CLIENT_CONFIGS.get(client)
        if path is not None:
            targets.append((client, path))
    for directory in extra_dirs:
        if not directory.exists():
            warn(f"search directory does not exist: {directory}")
            continue
        for path in sorted(directory.rglob("*.json")):
            if any(path == known for _, known in targets):
                continue
            targets.append(("dir:" + directory.name, path))
    return targets


def cmd_find(args: argparse.Namespace) -> int:
    clients = args.client or list(CLIENT_CONFIGS)
    targets = iter_targets(clients, [Path(d).expanduser() for d in args.dir])
    any_found = False
    for client, path in targets:
        if not path.exists():
            if args.verbose:
                log(f"[{client}] {path} (missing)")
            continue
        data = load_json(path)
        if data is None:
            continue
        found = find_entry(data)
        if found is None:
            if args.verbose:
                log(f"[{client}] {path} (no '{SERVER_NAME}' entry)")
            continue
        any_found = True
        _section, entry = found
        stale = is_stale(entry, REPO_ROOT)
        status = "STALE" if stale else "ok"
        log(f"[{client}] {path}  -> {status}")
        for ref in collect_paths(entry):
            marker = "  ! " if remap_repo_path(ref, REPO_ROOT) != ref else "    "
            log(f"{marker}{ref}")
    if not any_found:
        log("No kicad MCP entries found.")
        return 1
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    clients = args.client or list(CLIENT_CONFIGS)
    targets = iter_targets(clients, [Path(d).expanduser() for d in args.dir])
    stale_count = 0
    for client, path in targets:
        if not path.exists():
            continue
        data = load_json(path)
        if data is None:
            continue
        found = find_entry(data)
        if found is None:
            continue
        _section, entry = found
        if is_stale(entry, REPO_ROOT):
            stale_count += 1
            log(f"STALE: [{client}] {path}")
            for ref in collect_paths(entry):
                if remap_repo_path(ref, REPO_ROOT) != ref:
                    log(f"    {ref}")
                    log(f" -> {remap_repo_path(ref, REPO_ROOT)}")
        else:
            log(f"ok:    [{client}] {path}")
    if stale_count:
        log(f"\n{stale_count} config file(s) point outside {REPO_ROOT}.")
        return 1
    log(f"\nAll kicad entries point inside {REPO_ROOT}.")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    clients = args.client or list(CLIENT_CONFIGS)
    targets = iter_targets(clients, [Path(d).expanduser() for d in args.dir])
    changed = 0
    for client, path in targets:
        if not path.exists():
            continue
        data = load_json(path)
        if data is None:
            continue
        found = find_entry(data)
        if found is None:
            continue
        section, entry = found
        if not is_stale(entry, REPO_ROOT):
            log(f"ok:    [{client}] {path} (already current)")
            continue
        new_entry = remap(entry, REPO_ROOT)
        data[section][SERVER_NAME] = new_entry
        changed += 1
        log(f"update [{client}] {path}")
        for ref in collect_paths(entry):
            new_ref = remap_repo_path(ref, REPO_ROOT)
            if new_ref != ref:
                log(f"    {ref}")
                log(f" -> {new_ref}")
        if args.apply:
            bak = write_json(path, data)
            if bak:
                log(f"    backup: {bak}")
        else:
            log("    (dry run; pass --apply to write)")
    if changed and not args.apply:
        log("\nDry run only. Re-run with --apply to write the changes.")
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    client = args.client_name
    path = Path(args.config).expanduser() if args.config else CLIENT_CONFIGS.get(client)
    if path is None:
        error(f"unknown client '{client}' and no --config given")
        return 2

    python_exe = args.python or venv_python()
    entry = build_entry(client, python_exe, args.transport, args.name)
    env_key = "environment" if client == "gigacode" else "env"
    if args.pythonpath:
        entry.setdefault(env_key, {})["PYTHONPATH"] = args.pythonpath
    for item in args.env:
        if "=" in item:
            key, value = item.split("=", 1)
            entry.setdefault(env_key, {})[key] = value

    data: Dict[str, Any] = {}
    if path.exists():
        loaded = load_json(path)
        if loaded is None:
            return 2
        data = loaded

    section = "mcp" if client == "gigacode" else "mcpServers"
    container = data.get(section)
    if not isinstance(container, dict):
        container = {}
        data[section] = container

    had_entry = SERVER_NAME in container
    # Preserve any existing environment block for this client.
    existing = container.get(SERVER_NAME)
    if isinstance(existing, dict):
        for env_key in ("env", "environment"):
            if isinstance(existing.get(env_key), dict):
                entry.setdefault(env_key, {}).update(existing[env_key])
    container[SERVER_NAME] = entry

    log(f"client:   {client}")
    log(f"config:   {path}")
    log(f"section:  {section}.{SERVER_NAME}  ({'replaced' if had_entry else 'added'})")
    log("entry:")
    log(json.dumps(entry, indent=2, ensure_ascii=False))

    if args.print_only:
        log("\n(merged config preview)")
        log(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    if not args.apply:
        log("\n(dry run; pass --apply to write)")
        return 0

    if not args.yes:
        reply = input(f"Write this configuration to {path} ? [y/N] ").strip().lower()
        if reply not in ("y", "yes"):
            log("Aborted.")
            return 0

    bak = write_json(path, data)
    if bak:
        log(f"backup written: {bak}")
    log(f"configuration updated: {path}")
    return 0


def cmd_detect(args: argparse.Namespace) -> int:
    """Report an interpreter that imports pcbnew (mirrors setup-linux.sh)."""
    import importlib.util  # local import keeps the module import-light

    candidates: List[str] = []
    if os.environ.get("KICAD_PYTHON"):
        candidates.append(os.environ["KICAD_PYTHON"])
    candidates += [
        "/usr/lib/kicad/bin/python3",
        "/usr/local/lib/kicad/bin/python3",
        "/opt/kicad/bin/python3",
        shutil.which("python3") or "",
        sys.executable,
        "/usr/bin/python3",
    ]
    for candidate in candidates:
        if not candidate or not os.path.exists(candidate):
            continue
        try:
            spec = importlib.util.find_spec("pcbnew")
        except Exception:  # pragma: no cover - defensive
            spec = None
        # find_spec uses THIS interpreter; shell out for a true probe.
        import subprocess

        probe = subprocess.run(
            [candidate, "-c", "import pcbnew; print(pcbnew.GetBuildVersion())"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            log(f"python  : {candidate}")
            log(f"pcbnew  : {probe.stdout.strip()}")
            return 0
    error("no interpreter imported pcbnew; set KICAD_PYTHON")
    return 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent_config_helper.py",
        description="Find, verify and update the kicad MCP entry in agent configs.",
    )
    parser.add_argument(
        "--client",
        action="append",
        choices=list(CLIENT_CONFIGS),
        help="restrict to a client (repeatable); default: all known clients",
    )
    parser.add_argument(
        "--dir",
        action="append",
        default=[],
        help="also scan this directory recursively for *.json (repeatable)",
    )
    parser.add_argument("--verbose", action="store_true", help="list missing/empty files")
    parser.add_argument("--json", action="store_true", help="(reserved) machine-readable output")

    sub = parser.add_subparsers(dest="command")

    p_find = sub.add_parser("find", help="locate kicad entries and their staleness")
    p_find.set_defaults(func=cmd_find)

    p_verify = sub.add_parser("verify", help="fail when an entry points outside this checkout")
    p_verify.set_defaults(func=cmd_verify)

    p_update = sub.add_parser("update", help="re-root stale entries to this checkout")
    p_update.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    p_update.set_defaults(func=cmd_update)

    p_merge = sub.add_parser("merge", help="add/refresh the kicad entry for one client")
    p_merge.add_argument("--client-name", default="sourcecraft",
                         choices=list(CLIENT_CONFIGS), help="client whose shape to use")
    p_merge.add_argument("--config", help="explicit config file path")
    p_merge.add_argument("--name", default=SERVER_NAME, help="server entry name (default: kicad)")
    p_merge.add_argument("--python", help="interpreter for the server (default: repo venv)")
    p_merge.add_argument("--pythonpath", help="PYTHONPATH for the entry")
    p_merge.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="extra environment variable for the entry (repeatable)",
    )
    p_merge.add_argument("--transport", choices=("python", "node"), default="python")
    p_merge.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    p_merge.add_argument("--print-only", action="store_true", help="print the merged config and exit")
    p_merge.add_argument("--yes", action="store_true", help="do not prompt before writing")
    p_merge.set_defaults(func=cmd_merge)

    p_detect = sub.add_parser("detect", help="report an interpreter that imports pcbnew")
    p_detect.set_defaults(func=cmd_detect)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # Default action: report what is where.
        args = parser.parse_args((argv or sys.argv[1:] or []) + ["find"])
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
