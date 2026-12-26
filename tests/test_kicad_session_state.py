"""Tests for the persistent KiCad-session tracker.

The MCP server is long-lived while the KiCad GUI can be started, closed or
reopened with a different project. These tests pin the observation contract:
a first sighting is "opened", the same pid+start is "unchanged", a new pid is
"restarted", a different open board is "project_changed", and no process is
"not_running" - all persisted to disk with a timestamp.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

import kicad_api.session_state as ss  # noqa: E402
from kicad_api.session_state import KiCadSessionTracker, describe_change  # noqa: E402

pytestmark = pytest.mark.unit


def _tracker(tmp_path, monkeypatch, pids, token="111", start=1000.0):
    monkeypatch.setattr(ss, "list_kicad_pids", lambda: list(pids))
    monkeypatch.setattr(ss, "_proc_start_token", lambda pid: token if pid else None)
    monkeypatch.setattr(ss, "_proc_start_epoch", lambda pid: start if pid else None)
    return KiCadSessionTracker(path=tmp_path / "session.json")


def test_first_observation_reports_opened(tmp_path, monkeypatch):
    t = _tracker(tmp_path, monkeypatch, [1234])
    state = t.observe(open_board="/p/a.kicad_pcb")

    assert state["change"] == "opened"
    assert state["sessionId"] == "1234:111"
    assert state["pid"] == 1234
    assert state["openBoard"] == "/p/a.kicad_pcb"
    assert state["lastSeenAt"]
    assert (tmp_path / "session.json").exists()


def test_unchanged_when_same_pid_and_board(tmp_path, monkeypatch):
    t = _tracker(tmp_path, monkeypatch, [1234])
    t.observe(open_board="/p/a.kicad_pcb")
    assert t.observe(open_board="/p/a.kicad_pcb")["change"] == "unchanged"


def test_restarted_when_pid_changes(tmp_path, monkeypatch):
    t = _tracker(tmp_path, monkeypatch, [1234])
    t.observe(open_board="/p/a.kicad_pcb")
    monkeypatch.setattr(ss, "list_kicad_pids", lambda: [9999])
    monkeypatch.setattr(ss, "_proc_start_token", lambda pid: "222" if pid else None)

    state = t.observe(open_board="/p/a.kicad_pcb", force=True)
    assert state["change"] == "restarted"
    assert state["sessionId"] == "9999:222"


def test_project_changed_when_open_board_differs(tmp_path, monkeypatch):
    t = _tracker(tmp_path, monkeypatch, [1234])
    t.observe(open_board="/p/a.kicad_pcb")
    assert t.observe(open_board="/p/b.kicad_pcb")["change"] == "project_changed"


def test_not_running_when_no_pids(tmp_path, monkeypatch):
    t = _tracker(tmp_path, monkeypatch, [])
    state = t.observe()

    assert state["change"] == "not_running"
    assert state["kicadRunning"] is False
    assert state["pid"] is None


def test_observation_survives_a_server_restart(tmp_path, monkeypatch):
    _tracker(tmp_path, monkeypatch, [1234]).observe(open_board="/p/a.kicad_pcb")
    # A brand-new tracker (fresh MCP server) reading the file sees the same KiCad.
    state = KiCadSessionTracker(path=tmp_path / "session.json").observe(
        open_board="/p/a.kicad_pcb"
    )
    assert state["change"] == "unchanged"


def test_observe_keeps_previous_board_when_not_supplied(tmp_path, monkeypatch):
    t = _tracker(tmp_path, monkeypatch, [1234])
    t.observe(open_board="/p/a.kicad_pcb")
    assert t.observe()["openBoard"] == "/p/a.kicad_pcb"


def test_corrupt_session_file_is_ignored(tmp_path, monkeypatch):
    (tmp_path / "session.json").write_text("{not json")
    state = _tracker(tmp_path, monkeypatch, [1234]).observe(open_board="/p/a.kicad_pcb")
    assert state["change"] == "opened"


def test_summary_mentions_pid_and_board(tmp_path, monkeypatch):
    t = _tracker(tmp_path, monkeypatch, [1234])
    text = KiCadSessionTracker.summary(t.observe(open_board="/p/a.kicad_pcb"))
    assert "1234" in text and "a.kicad_pcb" in text


def test_summary_when_not_running(tmp_path, monkeypatch):
    state = _tracker(tmp_path, monkeypatch, []).observe()
    assert "not running" in KiCadSessionTracker.summary(state).lower()


def test_describe_change_codes():
    assert "reopened" in describe_change("restarted")
    assert describe_change("not_running")
    assert describe_change("unknown")


def test_attach_session_adds_snapshot_and_change_warning():
    from kicad_interface import KiCADInterface

    iface = KiCADInterface.__new__(KiCADInterface)
    iface._last_session = {
        "change": "restarted",
        "changeMessage": "KiCad was closed and reopened; the previous session is gone.",
        "pid": 4321,
    }
    result = {"success": True}
    iface._attach_session(result)

    assert result["kicadSession"]["pid"] == 4321
    assert any("reopened" in w for w in result["warnings"])


def test_attach_session_is_a_noop_without_a_session():
    from kicad_interface import KiCADInterface

    iface = KiCADInterface.__new__(KiCADInterface)
    iface._last_session = None
    result = {"success": True}
    iface._attach_session(result)
    assert "kicadSession" not in result
