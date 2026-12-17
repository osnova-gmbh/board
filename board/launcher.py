"""Fast Desktop launcher with a lightweight Board-styled splash window until /api/health is ready.

Kept strictly stdlib-only so startup adds <25 ms before spawning server.py and displaying the splash.
Visual tokens match Board's Settings sheet in static/board.css (--table, --paper, --ink, --muted,
--mark, --green, --wash, --orange; JetBrains Mono + DM Sans fallbacks).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import suppress
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
NO_WINDOW = 0x08000000
NEW_PROCESS_GROUP = 0x00000200
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}

# Exact Board Settings palette from static/board.css
PALETTE: dict[str, str] = {
    "table": "#f4f2eb",
    "paper": "#fbfaf5",
    "ink": "#292d27",
    "muted": "#595c53",
    "line": "#d9d9cd",
    "mark": "#565c4b",
    "inner_line": "#d5d6cd",
    "green": "#3b5948",
    "green_ring": "#536149",
    "wash": "#e7ecdf",
    "orange": "#ad5c3a",
    "warn_ink": "#87432c",
}

SPLASH_FRAMES: tuple[str, ...] = (
    "Board is starting.",
    "Board is starting..",
    "Board is starting...",
)
SPLASH_WIDTH = 392
SPLASH_HEIGHT = 152
ANIM_INTERVAL_MS = 320


def _parse_dotenv_value(raw: str) -> str:
    val = raw.lstrip()
    if not val:
        return ""
    if val[0] == "'":
        end = val.find("'", 1)
        return val[1:end] if end != -1 else val[1:].rstrip()
    if val[0] == '"':
        out: list[str] = []
        i = 1
        while i < len(val):
            ch = val[i]
            if ch == "\\" and i + 1 < len(val) and val[i + 1] in _ESCAPES:
                out.append(_ESCAPES[val[i + 1]])
                i += 2
                continue
            if ch == '"':
                return "".join(out)
            out.append(ch)
            i += 1
        return "".join(out)
    for i, ch in enumerate(val):
        if ch == "#" and i > 0 and val[i - 1].isspace():
            val = val[:i]
            break
    return val.strip()


def load_dotenv_file(repo_dir: pathlib.Path) -> dict[str, str]:
    """Read repo_dir/.env without importing heavy board modules."""
    dotenv = repo_dir / ".env"
    if not dotenv.is_file():
        return {}
    parsed: dict[str, str] = {}
    with suppress(OSError):
        for line in dotenv.read_text(encoding="utf-8-sig").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export") and len(stripped) > 6 and stripped[6].isspace():
                stripped = stripped[6:].lstrip()
            if "=" not in stripped:
                continue
            key, raw_val = stripped.split("=", 1)
            key = key.strip()
            if _ENV_KEY.match(key):
                parsed[key] = _parse_dotenv_value(raw_val)
    return parsed


def resolve_port_and_data(repo_dir: pathlib.Path) -> tuple[int, pathlib.Path]:
    dotenv = load_dotenv_file(repo_dir)
    raw_port = os.environ.get("BOARD_PORT") or dotenv.get("BOARD_PORT") or "7820"
    try:
        port = int(raw_port)
    except ValueError:
        port = 7820
    raw_data = os.environ.get("BOARD_DATA") or dotenv.get("BOARD_DATA")
    data = pathlib.Path(raw_data) if raw_data else (repo_dir / "data")
    if not data.is_absolute():
        data = repo_dir / data
    return port, data.resolve()


def health_check(port: int, timeout: float = 0.35) -> dict[str, Any] | None:
    """Fast loopback GET /api/health check. Returns parsed JSON when ok=True, else None."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            return None
        parsed = json.loads(body.decode("utf-8"))
        return parsed if isinstance(parsed, dict) and parsed.get("ok") is True else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        if conn is not None:
            with suppress(OSError):
                conn.close()


def tcp_listening(port: int, timeout: float = 0.12) -> bool:
    """Sub-millisecond check whether anything is accepting TCP connections on 127.0.0.1:port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _pick_font(families: set[str], candidates: tuple[str, ...], fallback: str) -> str:
    lower_map = {name.lower(): name for name in families}
    for cand in candidates:
        hit = lower_map.get(cand.lower())
        if hit:
            return hit
    return fallback


def _server_python(py_exe: str | None = None) -> str:
    """Resolve console python.exe (not pythonw.exe) for spawning server.py cleanly."""
    exe = pathlib.Path(py_exe or sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return str(exe)


def _spawn_server(repo_dir: pathlib.Path, data_dir: pathlib.Path, port: int, *, python_exe: str | None = None) -> tuple[subprocess.Popen[Any], pathlib.Path]:
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "board-server.log"
    env = dict(os.environ)
    for k in (
        "CODEX_WINDOWS_REGISTERED_CORE", "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", "CODEX_SANDBOX",
        "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_WORK_DESKTOP",
    ):
        env.pop(k, None)
    env["BOARD_PORT"] = str(port)
    env["BOARD_DATA"] = str(data_dir)
    env["BOARD_NO_BROWSER"] = "1"  # launcher opens the browser the instant /api/health is ready
    cmd = [_server_python(python_exe), "-I", str(repo_dir / "server.py")]
    flags = (NEW_PROCESS_GROUP | NO_WINDOW) if os.name == "nt" else 0
    with log_path.open("a", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            cmd,
            cwd=str(repo_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=os.name != "nt",
            creationflags=flags,
        )
    return proc, log_path


def _enable_hidpi() -> None:
    if sys.platform != "win32":
        return
    with suppress(Exception):
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]


class SplashApp:
    """Lightweight Tkinter splash styled after Board's Settings sheet with animated dots."""

    def __init__(self, port: int, *, headless_frame_hook: Any = None) -> None:
        _enable_hidpi()
        import tkinter as tk
        import tkinter.font as tkfont

        self.tk = tk
        self.port = port
        self.frame_idx = 0
        self.error_text = ""
        self._closed = False
        self._after_id: str | None = None
        self._frame_hook = headless_frame_hook

        root = tk.Tk()
        root.title("board")
        root.overrideredirect(True)
        root.configure(bg=PALETTE["table"])
        try:
            root.attributes("-topmost", True)
        except tk.TclError:
            pass

        sw = max(root.winfo_screenwidth(), SPLASH_WIDTH + 40)
        sh = max(root.winfo_screenheight(), SPLASH_HEIGHT + 40)
        x = (sw - SPLASH_WIDTH) // 2
        y = (sh - SPLASH_HEIGHT) // 2
        root.geometry(f"{SPLASH_WIDTH}x{SPLASH_HEIGHT}+{x}+{y}")

        families = set(tkfont.families(root))
        mono_family = _pick_font(families, ("JetBrains Mono", "Cascadia Mono", "Consolas", "DejaVu Sans Mono"), "Courier")
        sans_family = _pick_font(families, ("DM Sans", "Segoe UI", "DejaVu Sans", "Liberation Sans", "Helvetica"), "Helvetica")
        self.mono_font = tkfont.Font(root=root, family=mono_family, size=16, weight="bold")
        self.sub_mono_font = tkfont.Font(root=root, family=mono_family, size=9)
        self.status_font = tkfont.Font(root=root, family=sans_family, size=12, weight="normal")

        canvas = tk.Canvas(
            root,
            width=SPLASH_WIDTH,
            height=SPLASH_HEIGHT,
            bg=PALETTE["table"],
            highlightthickness=0,
            bd=0,
        )
        canvas.pack(fill="both", expand=True)

        # Signature Board .marked double-bordered paper card on warm --table background.
        pad = 10
        x1, y1, x2, y2 = pad, pad, SPLASH_WIDTH - pad, SPLASH_HEIGHT - pad
        canvas.create_rectangle(x1, y1, x2, y2, fill=PALETTE["paper"], outline=PALETTE["mark"], width=1.8)
        canvas.create_rectangle(x1 + 4, y1 + 4, x2 - 4, y2 - 4, fill="", outline=PALETTE["inner_line"], width=1)

        # Top brand row ("board" in bold monospace + muted address badge).
        canvas.create_text(
            x1 + 24, y1 + 19,
            text="board",
            anchor="nw",
            fill=PALETTE["ink"],
            font=self.mono_font,
        )
        canvas.create_text(
            x2 - 24, y1 + 25,
            text=f"127.0.0.1:{port}",
            anchor="ne",
            fill=PALETTE["muted"],
            font=self.sub_mono_font,
        )
        # Subtle divider matching Settings header hairline.
        canvas.create_line(x1 + 24, y1 + 53, x2 - 24, y1 + 53, fill=PALETTE["line"], width=1)

        # Status row: sage-green Board orb + optically centered 2-line status block (zero dot jitter).
        cx, cy = x1 + 38, y1 + 91
        self._orb_outer = canvas.create_oval(
            cx - 13, cy - 13, cx + 13, cy + 13,
            fill=PALETTE["wash"], outline=PALETTE["green_ring"], width=1.8,
        )
        self._orb_dot = canvas.create_oval(
            cx - 5, cy - 5, cx + 5, cy + 5,
            fill=PALETTE["green"], outline="",
        )
        self._status_item = canvas.create_text(
            cx + 24, cy - 8,
            text=SPLASH_FRAMES[0],
            anchor="w",
            fill=PALETTE["ink"],
            font=self.status_font,
        )
        self._caption_item = canvas.create_text(
            cx + 24, cy + 13,
            text="waiting for /api/health",
            anchor="w",
            fill=PALETTE["muted"],
            font=self.sub_mono_font,
        )

        self.root = root
        self.canvas = canvas
        self._cx, self._cy = cx, cy

    def set_frame(self, idx: int) -> None:
        if self._closed:
            return
        self.frame_idx = idx % len(SPLASH_FRAMES)
        self.canvas.itemconfigure(self._status_item, text=SPLASH_FRAMES[self.frame_idx])
        # Subtle breathing radius on the sage orb dot (4.5 -> 5.5 -> 6.5 px).
        r = 4.5 + self.frame_idx * 1.0
        self.canvas.coords(self._orb_dot, self._cx - r, self._cy - r, self._cx + r, self._cy + r)

    def show_error(self, message: str) -> None:
        if self._closed:
            return
        self.error_text = message
        self.canvas.itemconfigure(self._orb_dot, fill=PALETTE["orange"])
        self.canvas.itemconfigure(self._orb_outer, fill="#f5e8df", outline=PALETTE["warn_ink"])
        self.canvas.itemconfigure(self._status_item, text="Board could not start", fill=PALETTE["warn_ink"])
        short = " ".join(message.split())[:46]
        self.canvas.itemconfigure(self._caption_item, text=short, fill=PALETTE["warn_ink"])

    def _tick(self) -> None:
        if self._closed or self.error_text:
            return
        self.set_frame(self.frame_idx + 1)
        if callable(self._frame_hook):
            self._frame_hook(self)
        self._after_id = self.root.after(ANIM_INTERVAL_MS, self._tick)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            if self._after_id is not None:
                self.root.after_cancel(self._after_id)
        with suppress(Exception):
            self.root.quit()
        with suppress(Exception):
            self.root.destroy()

    def run_until(self, done_event: threading.Event, result: dict[str, Any]) -> None:
        def poll_done() -> None:
            if self._closed:
                return
            if done_event.is_set():
                err = str(result.get("error") or "")
                if err and not self.error_text:
                    self.show_error(err)
                    self.root.after(1800, self.close)
                    return
                self.close()
                return
            self.root.after(40, poll_done)

        self._after_id = self.root.after(ANIM_INTERVAL_MS, self._tick)
        self.root.after(40, poll_done)
        self.root.mainloop()


def launch(
    repo_dir: pathlib.Path | None = None,
    *,
    open_browser: bool = True,
    show_splash: bool = True,
    wait_s: float = 30.0,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Start Board if needed, showing the animated Board splash until /api/health is ready."""
    t0 = time.perf_counter()
    root_dir = (repo_dir or HERE).resolve()
    port, data_dir = resolve_port_and_data(root_dir)
    url = f"http://127.0.0.1:{port}/"
    if os.environ.get("BOARD_NO_BROWSER") == "1":
        open_browser = False
    if os.environ.get("BOARD_NO_SPLASH") == "1":
        show_splash = False

    # Fast path (<5 ms when already running): probe loopback TCP first, then /api/health.
    if tcp_listening(port):
        health = health_check(port, timeout=0.6)
        if health is not None:
            if open_browser:
                webbrowser.open(url)
            return {
                "status": "already-running",
                "port": port,
                "url": url,
                "health": health,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

    proc, log_path = _spawn_server(root_dir, data_dir, port, python_exe=python_exe)
    done = threading.Event()
    result: dict[str, Any] = {"status": "starting", "port": port, "pid": proc.pid, "url": url}

    def wait_health() -> None:
        deadline = time.monotonic() + max(1.0, wait_s)
        interval = 0.05
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = ""
                if log_path.is_file():
                    with suppress(OSError):
                        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                        if lines:
                            tail = lines[-1][:180]
                result.update(status="failed", error=f"server exited ({proc.returncode})" + (f": {tail}" if tail else ""))
                done.set()
                return
            health = health_check(port, timeout=0.35)
            if health is not None:
                result.update(
                    status="started",
                    health=health,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                )
                done.set()
                return
            time.sleep(interval)
            interval = min(0.15, interval + 0.01)
        result.update(status="timeout", error=f"Board did not answer /api/health within {wait_s:.0f}s")
        done.set()

    poller = threading.Thread(target=wait_health, daemon=True, name="launcher-health")
    poller.start()

    splash_shown = False
    if show_splash:
        try:
            splash = SplashApp(port)
            splash_shown = True
            splash.run_until(done, result)
        except Exception:
            # Headless / missing DISPLAY / Tcl error: fall back cleanly to silent wait.
            splash_shown = False

    if not done.is_set():
        done.wait(timeout=max(1.0, wait_s) + 2.0)
    poller.join(timeout=1.0)
    result["splash"] = splash_shown
    result.setdefault("elapsed_ms", round((time.perf_counter() - t0) * 1000, 1))
    if result.get("status") == "started" and open_browser:
        webbrowser.open(url)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fast Board Desktop launcher with animated splash")
    parser.add_argument("--dir", default=str(HERE), help="Board checkout directory")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser after startup")
    parser.add_argument("--no-splash", action="store_true", help="Do not open splash window")
    parser.add_argument("--wait-s", type=float, default=30.0, help="Health-check timeout in seconds")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON result to stdout")
    args = parser.parse_args(argv)
    res = launch(
        pathlib.Path(args.dir),
        open_browser=not args.no_browser,
        show_splash=not args.no_splash,
        wait_s=args.wait_s,
    )
    if args.as_json:
        print(json.dumps(res, indent=2))
    elif res.get("status") not in ("started", "already-running"):
        print(res.get("error") or f"Board launch failed ({res.get('status')})", file=sys.stderr)
    return 0 if res.get("status") in ("started", "already-running") else 1


if __name__ == "__main__":
    raise SystemExit(main())
