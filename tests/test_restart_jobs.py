"""Real job handles and processes: graceful detach, crash close, and explicit tree stop."""
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("mode", ["restart", "close", "stop", "detached-stop"])
def test_job_lifetime(tmp_path, mode):
    # Isolate the job registry and BOARD_DATA from the test runner and other tests.
    script = r'''
import ctypes
import pathlib
import subprocess
import sys
import time
from board import peers, runs

mode, marker = sys.argv[1:]
windows = sys.platform == "win32"
child_code = """
import pathlib, subprocess, sys, time
leaf = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
marker = pathlib.Path(sys.argv[1])
ready = marker.with_suffix(".tmp")
ready.write_text(str(leaf.pid))
ready.replace(marker)
time.sleep(120)
"""
leaf_handle = None
child = subprocess.Popen(
    [sys.executable, "-c", child_code, marker],
    creationflags=4 if windows else 0, start_new_session=not windows,
)
try:
    peers.contain(child, "T-restart")
    deadline = time.monotonic() + 15
    leaf_pid = 0
    while not leaf_pid:
        try:
            leaf_pid = int(pathlib.Path(marker).read_text().strip())
        except (FileNotFoundError, PermissionError, ValueError):
            assert child.poll() is None, "child died before readiness"
            assert time.monotonic() < deadline, "child never resumed"
            time.sleep(.02)
    if windows:
        assert child.pid in peers._job_roots.values(), "real job assignment failed"
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        leaf_handle = kernel.OpenProcess(0x100000, False, leaf_pid)
        assert leaf_handle, "could not observe real descendant"
        leaf_handle = wintypes.HANDLE(leaf_handle)
    if mode in ("restart", "detached-stop"):
        peers.detach_for_restart()
    if mode in ("stop", "detached-stop"):
        runs.kill_tree(child)
        child.wait(timeout=15)
    elif windows:
        from ctypes import wintypes
        with peers._jobs_lock:
            job = next(h for h, pid in peers._job_roots.items() if pid == child.pid)
            assert ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(wintypes.HANDLE(job))
            del peers._jobs[job]
            del peers._job_roots[job]
        if mode == "close":
            child.wait(timeout=15)
        else:
            time.sleep(.3)
            assert child.poll() is None, "graceful restart killed the real child"
    else:
        time.sleep(.1)
        assert child.poll() is None, "non-Windows detach must be a no-op"
    if windows:
        expected = 258 if mode == "restart" else 0  # WAIT_TIMEOUT versus signaled termination
        assert kernel.WaitForSingleObject(leaf_handle, 5000 if expected == 0 else 0) == expected, "descendant lifetime"
finally:
    if child.poll() is None:
        runs.kill_tree(child)
    child.wait(timeout=15)
    if leaf_handle:
        kernel.CloseHandle(leaf_handle)
'''
    result = subprocess.run([sys.executable, "-c", script, mode, str(tmp_path / "ready")], cwd=ROOT,
                            env={**os.environ, "BOARD_DATA": str(tmp_path / "data")},
                            capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
