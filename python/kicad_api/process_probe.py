"""Live KiCad document discovery that does not depend on kipy.

KiCad 10.0.9's project manager hosts the IPC API socket but does **not**
implement ``GetOpenDocuments``: ``kipy.get_open_documents`` raises
``ApiError: no handler available for request of type
kiapi.common.commands.GetOpenDocuments`` whenever only the project manager (or
eeschema) is running. The IPC getters in :mod:`kicad_api.ipc_backend` therefore
return ``None``/``[]``, and the session tracker keeps a stale ``openBoard`` from
an earlier project.

This module reconstructs the same information from the operating system, which
works whether the editors are open or not:

* ``/proc/<pid>/comm``    which KiCad binary is running (kicad/eeschema/pcbnew)
* ``/proc/<pid>/cmdline`` explicit ``.kicad_pro``/``.kicad_sch``/``.kicad_pcb``
                          arguments (checked before ``cwd``)
* ``/proc/<pid>/cwd``     the directory KiCad was started in
* ``~<name>.lck``         a file KiCad currently has open in an editor

A ``.lck`` carries only ``{"hostname": ..., "username": ...}`` -- **no PID** --
so a lock is treated as live only while a matching KiCad process is running,
which is what lets a crash's leftover locks be ignored.  Root schematic and the
active sub-sheets are reported separately.

Linux only; every entry point degrades to an empty result on other platforms and
never raises.
"""

from __future__ import annotations

import logging
import os
import platform
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

KICAD_COMMS = ("kicad", "eeschema", "pcbnew")
_EDITOR_COMMS = ("eeschema", "pcbnew")
_DOC_SUFFIXES = (".kicad_pro", ".kicad_sch", ".kicad_pcb")


@dataclass
class KiCadProcess:
    """One running KiCad binary and the project directory it points at."""

    pid: int
    comm: str
    cwd: Optional[str] = None
    args: List[str] = field(default_factory=list)
    project_dir: Optional[str] = None
    has_lock: bool = False

    @property
    def priority(self) -> int:
        """Editors outrank the project manager (0 = best)."""
        return 0 if self.comm in _EDITOR_COMMS else 1


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _project_dir_from_args(args: List[str], cwd: Optional[str]) -> Optional[str]:
    """Project directory named by an explicit document argument, else ``cwd``.

    A relative argument is resolved against the process's own ``cwd`` (not the
    server's), so a KiCad started with ``project.kicad_pro`` is located
    correctly.  ``cwd`` is only trusted when it actually holds a ``.kicad_pro``.
    """
    for arg in args[1:]:
        if not arg.endswith(_DOC_SUFFIXES):
            continue
        candidate = Path(arg)
        if not candidate.is_absolute() and cwd:
            candidate = Path(cwd) / candidate
        try:
            candidate = candidate.resolve()
        except OSError:
            continue
        if candidate.exists():
            return str(candidate.parent)
    if cwd:
        try:
            if any(Path(cwd).glob("*.kicad_pro")):
                return cwd
        except OSError:
            pass
    return None


def list_kicad_processes() -> List[KiCadProcess]:
    """Every running KiCad project-manager/editor process, best-effort."""
    if platform.system() != "Linux":
        return []
    procs: List[KiCadProcess] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return procs
    for entry in entries:
        if not entry.name.isdigit():
            continue
        comm = _read_text(entry / "comm")
        if not comm:
            continue
        comm = comm.strip()
        if comm not in KICAD_COMMS:
            continue
        try:
            pid = int(entry.name)
        except ValueError:
            continue
        raw = None
        try:
            raw = (entry / "cmdline").read_bytes().decode("utf-8", "ignore")
        except OSError:
            pass
        args = [a for a in raw.split("\x00") if a] if raw else []
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            cwd = None
        project_dir = _project_dir_from_args(args, cwd)
        has_lock = False
        if project_dir:
            try:
                has_lock = any(Path(project_dir).glob("~*.lck"))
            except OSError:
                has_lock = False
        procs.append(
            KiCadProcess(
                pid=pid,
                comm=comm,
                cwd=cwd,
                args=args,
                project_dir=project_dir,
                has_lock=has_lock,
            )
        )
    return procs


def resolve_active_project_dir() -> Optional[str]:
    """The project directory of the most relevant running KiCad process.

    Ordering: an editor (eeschema/pcbnew) beats the project manager; a directory
    that holds a live ``~*.lck`` beats one that does not; then the newest pid.
    """
    best: Optional[tuple] = None
    best_dir: Optional[str] = None
    for proc in list_kicad_processes():
        if not proc.project_dir:
            continue
        key = (proc.priority, 0 if proc.has_lock else 1, -proc.pid)
        if best is None or key < best:
            best, best_dir = key, proc.project_dir
    return best_dir


def _locks_are_live() -> bool:
    """Whether any KiCad process is running (a lock with no process is stale)."""
    return bool(list_kicad_processes())


def scan_project_dir(proj_dir: str | Path) -> Dict[str, Any]:
    """Classify the documents in a project directory.

    ``openSchematics`` / ``openBoards`` / ``openProjects`` come from the live
    ``~<name>.lck`` files; ``rootSchematic`` / ``rootBoard`` are derived from the
    project name.  ``rootSchematic`` is the root sheet, kept separate from any
    sub-sheets that happen to be open in eeschema.
    """
    proj = Path(proj_dir)
    open_schematics: List[str] = []
    open_boards: List[str] = []
    open_projects: List[str] = []
    live = _locks_are_live()
    if live:
        try:
            locks = sorted(proj.glob("~*.lck"))
        except OSError:
            locks = []
        for lock in locks:
            target = proj / lock.name[1:-4]  # strip leading '~' and trailing '.lck'
            if target.suffix == ".kicad_sch":
                open_schematics.append(str(target))
            elif target.suffix == ".kicad_pcb":
                open_boards.append(str(target))
            elif target.suffix == ".kicad_pro":
                open_projects.append(str(target))

    try:
        projects = sorted(proj.glob("*.kicad_pro"))
        schematics = sorted(str(p) for p in proj.glob("*.kicad_sch"))
    except OSError:
        projects, schematics = [], []
    base = projects[0].stem if projects else proj.name
    root_sch = proj / f"{base}.kicad_sch"
    root_pcb = proj / f"{base}.kicad_pcb"

    return {
        "projectDir": str(proj),
        "projectFile": str(projects[0]) if projects else None,
        "rootSchematic": str(root_sch) if root_sch.exists() else None,
        "rootBoard": str(root_pcb) if root_pcb.exists() else None,
        "openSchematics": sorted(open_schematics),
        "openBoards": sorted(open_boards),
        "openProjects": sorted(open_projects),
        "allSchematics": schematics,
    }


def detect_open_documents() -> Dict[str, Any]:
    """Best-effort live documents from the OS, without kipy.

    Returns ``projectDir``, ``openBoard`` (the board the PCB editor holds, or the
    active project's root board when only the project manager is open),
    ``openSchematics`` (root sheets the schematic editor holds), and the
    ``rootSchematic``.
    """
    empty = {
        "projectDir": None,
        "projectFile": None,
        "openBoard": None,
        "openSchematics": [],
        "rootSchematic": None,
        "source": "none",
    }
    proj = resolve_active_project_dir()
    if not proj:
        return empty
    info = scan_project_dir(proj)
    open_board = info["openBoards"][0] if info["openBoards"] else info["rootBoard"]
    return {
        "projectDir": proj,
        "projectFile": info["projectFile"],
        "openBoard": open_board,
        "openSchematics": info["openSchematics"],
        "rootSchematic": info["rootSchematic"],
        "source": "proc",
    }


def _main() -> None:  # pragma: no cover - manual diagnostics
    import json

    print("processes:", [f"{p.comm}({p.pid}) {p.project_dir}" for p in list_kicad_processes()])
    print(json.dumps(detect_open_documents(), indent=2, ensure_ascii=False))


if __name__ == "__main__":  # pragma: no cover
    _main()
