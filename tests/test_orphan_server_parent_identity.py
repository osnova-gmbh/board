"""An orphaned worktree server is judged by its parent's identity, never by the parent's PID alone."""
from __future__ import annotations

from board import stray_servers

ROOT = r"C:\Board checkout"
SCRIPT = ROOT + r"\.worktrees\T5\server.py"


def _server(pid: int, parent: int, born: int) -> dict:
    return {"pid": pid, "parent": parent, "name": "python.exe", "cmd": f'python -I "{SCRIPT}"', "born": born}


def _candidates(rows: list[dict]) -> dict[int, int]:
    saved = stray_servers.config.HERE
    stray_servers.config.HERE = ROOT
    try:
        return stray_servers.candidates(rows)
    finally:
        stray_servers.config.HERE = saved


def test_reused_parent_pid_younger_than_the_child_is_an_orphan() -> None:
    # The launcher (pid 500) exited and Windows gave pid 500 to an unrelated, later process.
    rows = [_server(40, parent=500, born=1000), {"pid": 500, "born": 5000}]
    assert _candidates(rows) == {40: 1000}


def test_live_parent_older_than_the_child_is_not_an_orphan() -> None:
    rows = [_server(40, parent=500, born=1000), {"pid": 500, "born": 200}]
    assert _candidates(rows) == {}


def test_missing_parent_is_an_orphan() -> None:
    assert _candidates([_server(40, parent=500, born=1000)]) == {40: 1000}
