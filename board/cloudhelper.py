"""The board's own keeper of cloud_helper.py: the one process that makes the RemoteTrigger calls of every Claude cloud
run of this board (`claude mcp serve`, no Claude Code start and no model call per look at a session).

The board starts it, not a run: a process a run starts stays in that run's job (board/peers.py) and ends with it. It is
started with the first Claude cloud run, and again by the watch below when a board that was restarted finds such runs
still going. It ends when this board ends (the helper watches its stdin, which only this process holds open), and is
started again when it ends on its own. A cloud run finds it through the file run.json names (cloud.run_config); a run
that gets no answer there makes its calls the old way, so nothing here ever stops a run.
The setting cloud_helper (default true) turns it off: every call is then made by a `claude -p` of its own.
"""
import atexit
import os
import pathlib
import subprocess
import sys
import threading
import time

from . import config, store
from .engines.caps import CLAUDE, engine_of

SCRIPT = "cloud_helper.py"
_lock = threading.Lock()
_stop = threading.Event()
_keeper: threading.Thread | None = None
_proc: "subprocess.Popen[bytes] | None" = None
_path = ""                       # the file the helper is kept for: the board's data folder (a test's changes with its board)


def file() -> pathlib.Path:
    return config.DATA / "cloud-helper.json"


def on() -> bool:
    return config.setting("cloud_helper", True) is not False


def ensure() -> str:
    """The file a cloud run finds the helper by, '' when the setting turns it off. The helper's keeper is started on
    first use and the call returns at once: no process is started on the caller's thread, so it may hold store.lock."""
    global _keeper, _path
    if not on():
        return ""
    path = str(file())
    with _lock:
        moved, _path = bool(_path) and _path != path, path
        old = _proc if moved else None
        if _keeper is None or not _keeper.is_alive():
            _stop.clear()
            _keeper = threading.Thread(target=_keep, name="cloud-helper", daemon=True)
            _keeper.start()
    if old is not None and old.stdin:
        try:
            old.stdin.close()            # the one for the other folder ends; the keeper starts one for this folder
        except OSError:
            pass
    return path


def helper_python() -> str:
    """Launch the stdlib-only helper directly so Popen owns the process that answers ping.

    On Windows a venv's python.exe can be a redirector with a different PID. Killing
    that launcher can leave the actual helper alive and still serving the old file.
    """
    if os.name == "nt":
        return getattr(sys, "_base_executable", None) or sys.executable
    return sys.executable


def _keep() -> None:
    """Start the helper and start it again whenever it ends, ever later when it ends at once."""
    global _proc
    wait = 1.0
    while not _stop.is_set():
        began = time.monotonic()
        with _lock:
            path = _path
        try:
            p = subprocess.Popen([helper_python(), "-I", str(config.RUNNERS / SCRIPT), path, config.CLAUDE],
                                 cwd=str(config.HERE), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, creationflags=config.NO_WINDOW if os.name == "nt" else 0,
                                 env=config.clean_env(strip_session=True))
        except OSError:
            p = None
        if p is not None:
            with _lock:
                _proc = p
            p.wait()
            with _lock:
                _proc = None
                moved = _path != path
            if moved:                    # ended for another folder's sake: that one starts at once
                wait = 1.0
                continue
        wait = 1.0 if time.monotonic() - began > 60 else min(wait * 2, 60.0)
        _stop.wait(wait)


def pid() -> int:
    """The helper's process id, 0 while there is none."""
    with _lock:
        return _proc.pid if _proc is not None and _proc.poll() is None else 0


def stop() -> None:
    """End the helper and its keeper (the board is closing). The helper ends by itself once its stdin closes."""
    _stop.set()
    with _lock:
        p = _proc
    if p is None:
        return
    try:
        if p.stdin:
            p.stdin.close()
        p.wait(timeout=8)
    except subprocess.TimeoutExpired:
        p.kill()
    except OSError:
        pass


def tick() -> None:
    """Registered on orch.WATCHES: a board that finds Claude cloud runs going (after its restart they still are) has
    the helper up for them, without waiting for the next run to start."""
    if not on():
        return
    with store.lock:
        going = any(t.get("cloud") and t.get("run") == "running" and str(t.get("cloudProvider") or engine_of(t)) == CLAUDE
                    for t in store.state["threads"].values() if isinstance(t, dict))
    if going:
        ensure()


atexit.register(stop)


_probe_lock = threading.Lock()
_probe_until = 0.0
_probe_reason: str | None = None


def _probe(cli: str) -> str:
    import json
    from .runners.cloud_helper import Tool

    reason = "Install or update Claude CLI and check PATH"
    try:
        version = subprocess.run([cli, "--version"], capture_output=True, timeout=5, stdin=subprocess.DEVNULL)
        if version.returncode or not version.stdout.strip():
            return reason
        reason = "Refresh Claude OAuth with claude auth login"
        auth = subprocess.run([cli, "auth", "status", "--json"], capture_output=True, timeout=8, stdin=subprocess.DEVNULL)
        if auth.returncode or json.loads(auth.stdout).get("loggedIn") is not True:
            return reason
        reason = "RemoteTrigger unavailable: update Claude CLI and check account access"
        tool = Tool(cli)
        try:
            tool._child()
        finally:
            tool.end()
        return ""
    except Exception:
        # CLI output and exception messages can contain credentials.
        return reason


def _refresh_probe() -> None:
    global _probe_until, _probe_reason
    reason = _probe(config.CLAUDE)
    with _probe_lock:
        _probe_reason = reason
        _probe_until = time.monotonic() + (60 if reason else 300)


def health() -> dict[str, object]:
    """Single background refresh across concurrent API and digest readers."""
    global _probe_until
    with _probe_lock:
        now = time.monotonic()
        if now >= _probe_until:
            _probe_until = float("inf")
            try:
                threading.Thread(target=_refresh_probe, daemon=True).start()
            except RuntimeError:
                _probe_until = now + 5
        # Only a completed probe can disqualify a peer during startup.
        if _probe_reason is None:
            return {"healthy": None, "diagnostic": "Cloud Claude check pending"}
        return {"healthy": not _probe_reason, "diagnostic": _probe_reason}
