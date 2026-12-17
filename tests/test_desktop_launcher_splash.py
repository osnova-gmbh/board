"""Behavioral tests for the fast Desktop launcher and animated Board-styled splash window.

Zero mocks: measures real import overhead, launches a real server.py subprocess until /api/health
returns 200, exercises the already-running fast path, and renders the live Tkinter SplashApp under
Xvfb (on Linux) or native Tk (on Windows) to verify animation frames and Settings-matched styling.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import textwrap
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_launcher_module_is_stdlib_only_and_imports_fast() -> None:
    """board.launcher must stay free of heavy imports (pydantic/board.app/board.store) so the splash appears immediately."""
    code = textwrap.dedent(f"""\
        import json, sys, time
        sys.path.insert(0, {str(ROOT)!r})
        t0 = time.perf_counter()
        import board.launcher as launcher
        ms = (time.perf_counter() - t0) * 1000
        heavy = [m for m in ("pydantic", "board.app", "board.store", "board.web") if m in sys.modules]
        print(json.dumps({{"ms": ms, "heavy": heavy, "frames": list(launcher.SPLASH_FRAMES), "palette": launcher.PALETTE}}))
    """)
    proc = subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT, capture_output=True, text=True, check=True, timeout=15)
    info = json.loads(proc.stdout)
    assert info["heavy"] == [], f"heavy modules imported by launcher: {info['heavy']}"
    assert info["frames"] == ["Board is starting.", "Board is starting..", "Board is starting..."]
    assert info["palette"]["table"] == "#f4f2eb"
    assert info["palette"]["paper"] == "#fbfaf5"
    assert info["palette"]["green"] == "#3b5948"
    assert info["palette"]["ink"] == "#292d27"


def test_launcher_starts_real_server_waits_for_health_and_fast_paths_when_running(tmp_path: pathlib.Path) -> None:
    """Real cold start via board.launcher waits for /api/health, then a second invocation takes the fast already-running path."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _free_port()
    settings = data_dir / "settings.json"
    settings.write_text(json.dumps({"ci_watch": False}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(
        BOARD_DATA=str(data_dir),
        BOARD_SETTINGS=str(settings),
        BOARD_AUTHORITY=str(data_dir / "authority.md"),
        BOARD_PORT=str(port),
        BOARD_NO_BROWSER="1",
        BOARD_NO_SPLASH="1",
        BOARD_SELF_UPDATE="0",
        BOARD_CLEANUP="0",
    )
    server_pid: int | None = None
    try:
        first = subprocess.run(
            [sys.executable, "-I", str(ROOT / "board" / "launcher.py"), "--dir", str(ROOT), "--no-browser", "--no-splash", "--json"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
        )
        assert first.returncode == 0, f"STDOUT:\n{first.stdout}\nSTDERR:\n{first.stderr}"
        r1 = json.loads(first.stdout)
        assert r1["status"] == "started"
        assert r1["port"] == port
        assert r1["health"]["ok"] is True
        server_pid = int(r1["pid"])

        # Second invocation sees /api/health immediately without spawning a second server.
        t0 = time.perf_counter()
        second = subprocess.run(
            [sys.executable, "-I", str(ROOT / "board" / "launcher.py"), "--dir", str(ROOT), "--no-browser", "--no-splash", "--json"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=15,
        )
        wall_ms = (time.perf_counter() - t0) * 1000
        assert second.returncode == 0, second.stderr
        r2 = json.loads(second.stdout)
        assert r2["status"] == "already-running"
        assert r2["port"] == port
        assert r2["health"]["ok"] is True
        assert wall_ms < 2500
    finally:
        if server_pid and server_pid > 0:
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/PID", str(server_pid), "/T", "/F"], capture_output=True, timeout=10)
                else:
                    os.kill(server_pid, 9)
            except OSError:
                pass


def test_start_board_cmd_uses_fast_launcher_without_personal_paths() -> None:
    cmd = (ROOT / "start-board.cmd").read_text(encoding="utf-8")
    assert r"C:\Users" not in cmd
    assert "uv python find" in cmd
    assert r"board\launcher.py" in cmd
    assert "pythonw.exe" in cmd


def test_splash_window_animates_dots_and_closes_when_ready() -> None:
    """Real Tkinter SplashApp animates 'Board is starting.' -> '..' -> '...' and closes cleanly when done_event fires."""
    script = textwrap.dedent(f"""\
        import json, sys, threading, time
        sys.path.insert(0, {str(ROOT)!r})
        from board.launcher import SplashApp, SPLASH_FRAMES

        seen = []
        done = threading.Event()
        result = {{"status": "started"}}

        def on_frame(app):
            seen.append(app.canvas.itemcget(app._status_item, "text"))
            if len(seen) >= 3:
                done.set()

        app = SplashApp(7820, headless_frame_hook=on_frame)
        initial = app.canvas.itemcget(app._status_item, "text")
        app.run_until(done, result)
        print(json.dumps({{"initial": initial, "seen": seen}}))
    """)
    cmd = [sys.executable, "-I", "-c", script]
    if sys.platform != "win32" and not os.environ.get("DISPLAY"):
        xvfb = shutil.which("xvfb-run")
        if not xvfb:
            pytest.skip("no DISPLAY or xvfb-run available for GUI splash test")
        cmd = [xvfb, "-a", *cmd]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    info = json.loads(proc.stdout)
    assert info["initial"] == "Board is starting."
    assert info["seen"][:3] == ["Board is starting..", "Board is starting...", "Board is starting."]
