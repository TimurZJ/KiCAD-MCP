"""KiCad GUI session tracking.

The MCP server is long-lived and talks to a KiCad GUI that can be started,
closed, or reopened with a different project at any moment.  Before touching
the design, every mutating command checks out the live KiCad session: which
process is running (pid + process start time = a stable ``session id``), which
board it has open, and whether that differs from the session recorded on disk.

The state is persisted to ``~/.kicad-mcp/session.json`` (override with
``KICAD_MCP_SESSION_FILE``) with a timestamp, so a restart of the MCP server
itself can still tell "KiCad is the same one" from "KiCad was reopened" and
report that back to the caller.

Nothing here imports pcbnew or kipy, so it is safe to use from tests and from
any backend.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger(__name__)

SESSION_FILE_ENV = "KICAD_MCP_SESSION_FILE"

# How long a cached pid scan stays valid, so a burst of commands does not spawn
# a pgrep per call. A pre-edit checkout always forces a fresh scan.
_PID_CACHE_TTL_SECONDS = 2.0


def _default_session_file() -> Path:
    override = os.environ.get(SESSION_FILE_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".kicad-mcp" / "session.json"


def _iso(epoch: Optional[float]) -> Optional[str]:
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _proc_start_epoch(pid: int) -> Optional[float]:
    """Process start time as a POSIX epoch, from /proc where available."""
    if platform.system() != "Linux":
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    try:
        # Field 22 is starttime in clock ticks since boot; the comm field (2)
        # may contain spaces and is wrapped in parens, so split after it.
        after_comm = stat.rsplit(")", 1)[1].split()
        start_ticks = int(after_comm[19])  # field 22 overall -> index 19 here
    except (IndexError, ValueError):
        return None
    try:
        hz = os.sysconf("SC_CLK_TCK") or 100
    except (ValueError, OSError):
        hz = 100
    boot_time: Optional[float] = None
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                boot_time = float(line.split()[1])
                break
    except OSError:
        boot_time = None
    if boot_time is None:
        return None
    return boot_time + (start_ticks / hz)


def _proc_start_token(pid: int) -> Optional[str]:
    """A stable token identifying one run of ``pid`` (survives pid reuse)."""
    if platform.system() == "Linux":
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            after_comm = stat.rsplit(")", 1)[1].split()
            return after_comm[19]
        except (OSError, IndexError):
            return None
    return None


def list_kicad_pids() -> List[int]:
    """PIDs of running KiCad GUI processes (best-effort, cross-platform)."""
    system = platform.system()
    pids: List[int] = []
    try:
        if system == "Windows":
            from utils.kicad_process import KiCADProcessManager

            for proc in KiCADProcessManager._windows_list_processes():
                name = str(proc.get("name", "")).lower()
                if name in ("kicad.exe", "pcbnew.exe", "eeschema.exe"):
                    try:
                        pids.append(int(proc.get("pid", "0")))
                    except (TypeError, ValueError):
                        pass
            return sorted(set(p for p in pids if p))
        # Linux / macOS: match the GUI binaries by exact process name.
        for pattern in ("kicad", "pcbnew", "eeschema"):
            result = subprocess.run(
                ["pgrep", "-x", pattern],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                creationflags=windows_no_console_flags(),
            )
            if result.returncode != 0:
                continue
            for token in result.stdout.split():
                try:
                    pids.append(int(token))
                except ValueError:
                    pass
    except Exception as e:  # pragma: no cover - defensive
        logger.debug(f"Could not enumerate KiCad processes: {e}")
    return sorted(set(pids))


def describe_change(change: str) -> str:
    """A one-line human explanation of a session change code."""
    return {
        "opened": "KiCad was opened (or the MCP server restarted) since the last check.",
        "restarted": "KiCad was closed and reopened; the previous session is gone.",
        "project_changed": "KiCad now has a different board open than last seen.",
        "not_running": "KiCad is not running.",
        "unchanged": "KiCad session unchanged.",
        "unknown": "KiCad session state could not be determined.",
    }.get(change, change)


class KiCadSessionTracker:
    """Reads the live KiCad process and persists the session to disk."""

    def __init__(
        self,
        path: Optional[Path] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path) if path is not None else _default_session_file()
        self._clock = clock
        self._pid_cache: Optional[tuple] = None  # (epoch, [pids])

    # -- persistence -------------------------------------------------------- #
    def read(self) -> Optional[Dict[str, Any]]:
        try:
            raw = self.path.read_text()
        except OSError:
            return None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            logger.debug("Session file is not valid JSON; ignoring it")
            return None
        return data if isinstance(data, dict) else None

    def write(self, state: Dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            # newline="\n" keeps the file LF-only on Windows; default=str makes a
            # stray non-serializable value (e.g. a test double) harmless.
            tmp.write_text(
                json.dumps(state, indent=2, ensure_ascii=False, default=str),
                newline="\n",
            )
            os.replace(tmp, self.path)
        except OSError as e:  # pragma: no cover - disk problems
            logger.warning(f"Could not persist KiCad session state: {e}")

    # -- observation -------------------------------------------------------- #
    def _cached_pids(self, force: bool) -> List[int]:
        now = self._clock()
        if (
            not force
            and self._pid_cache is not None
            and (now - self._pid_cache[0]) < _PID_CACHE_TTL_SECONDS
        ):
            return self._pid_cache[1]
        pids = list_kicad_pids()
        self._pid_cache = (now, pids)
        return pids

    def observe(
        self,
        *,
        kicad_version: Optional[str] = None,
        open_board: Optional[str] = None,
        open_schematics: Optional[List[str]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Snapshot the live KiCad session, compare to the stored one, persist.

        ``open_board`` / ``open_schematics`` are only recorded when the caller
        supplies them (``None`` keeps the previously stored value), because the
        IPC board API is not always reachable.
        """
        now = self._clock()
        pids = self._cached_pids(force)
        running = bool(pids)
        pid = pids[0] if pids else None
        token = _proc_start_token(pid) if pid else None
        session_id = f"{pid}:{token}" if pid and token else (str(pid) if pid else None)
        started_epoch = _proc_start_epoch(pid) if pid else None

        previous = self.read()

        if not running:
            change = "not_running"
        elif previous is None or not previous.get("sessionId"):
            change = "opened"
        elif previous.get("sessionId") != session_id:
            change = "restarted"
        elif open_board is not None and previous.get("openBoard") and (
            os.path.normcase(str(open_board)) != os.path.normcase(str(previous["openBoard"]))
        ):
            change = "project_changed"
        else:
            change = "unchanged"

        def _keep(key: str) -> Any:
            return (previous or {}).get(key)

        state: Dict[str, Any] = {
            "sessionId": session_id,
            "pid": pid,
            "kicadRunning": running,
            "kicadStartedAt": _iso(started_epoch) if started_epoch else _keep("kicadStartedAt"),
            "kicadVersion": kicad_version or _keep("kicadVersion"),
            "openBoard": open_board if open_board is not None else _keep("openBoard"),
            "openSchematics": (
                open_schematics if open_schematics is not None else _keep("openSchematics")
            ),
            "firstSeenAt": (previous or {}).get("firstSeenAt") or _iso(now),
            "lastSeenAt": _iso(now),
            "lastSeenEpoch": now,
            "change": change,
            "changeMessage": describe_change(change),
        }
        self.write(state)
        return state

    # -- reporting ---------------------------------------------------------- #
    @staticmethod
    def summary(state: Optional[Dict[str, Any]]) -> str:
        if not state:
            return "KiCad session state is unavailable."
        if not state.get("kicadRunning"):
            return "KiCad is not running."
        parts = [f"KiCad pid {state.get('pid')} (session {state.get('sessionId')})"]
        if state.get("kicadVersion"):
            parts.append(f"v{state['kicadVersion']}")
        if state.get("openBoard"):
            parts.append(f"open board: {state['openBoard']}")
        else:
            parts.append("no PCB open")
        return "; ".join(parts) + ". " + str(state.get("changeMessage") or "")
