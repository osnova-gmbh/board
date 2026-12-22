"""Manage isolated Main and Staging environments for Board.

Usage (from any Board checkout):
  python -I scripts/board_env.py init-staging ../board-staging --port 7821
  python -I scripts/board_env.py start --dir ../board-staging
  python -I scripts/board_env.py status --dir ../board-staging
  python -I scripts/board_env.py update-staging --dir ../board-staging --restart
  python -I scripts/board_env.py promote --staging ../board-staging --main . --restart
  python -I scripts/board_env.py stop --dir ../board-staging
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time
import webbrowser
from contextlib import suppress
from typing import Any

NO_WINDOW = 0x08000000
GIT_SAFE = [
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=NUL" if os.name == "nt" else "core.hooksPath=/dev/null",
    "-c", "diff.external=",
    "-c", "core.pager=cat",
    "-c", "submodule.recurse=false",
    "-c", "status.submoduleSummary=false",
    "-c", "gpg.program=false",
    "-c", "core.sshCommand=false",
    "-c", "credential.helper=",
    "--no-pager",
    "--no-optional-locks",   # a killed "git status" leaves no index.lock behind (board/config.py)
]
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_BOARD_ENV_KEYS = (
    "BOARD_PORT", "BOARD_DATA", "BOARD_SETTINGS", "BOARD_AUTHORITY", "BOARD_POLICY",
    "BOARD_SELF_UPDATE", "BOARD_NO_BROWSER", "BOARD_PAGE_FROM_DISK", "BOARD_CLEANUP",
    "BOARD_SESSION", "BOARD_SESSION_FILE", "BOARD_CANARY", "BOARD_ROLLBACK_SHA",
    "BOARD_SUPERVISED", "BOARD_AGENT_RUN",
)
_SPAWNED: dict[int, subprocess.Popen[Any]] = {}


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


def parse_dotenv(text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in text.splitlines():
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


def load_dir_env(repo_dir: pathlib.Path, *, include_os: bool = False) -> dict[str, str]:
    """Return effective environment values for repo_dir (.env + optional OS env)."""
    env = dict(os.environ) if include_os else {}
    dotenv_path = repo_dir / ".env"
    if dotenv_path.is_file():
        for key, val in parse_dotenv(dotenv_path.read_text(encoding="utf-8-sig")).items():
            env.setdefault(key, val)
    return env


def env_port(repo_dir: pathlib.Path) -> int:
    raw = load_dir_env(repo_dir).get("BOARD_PORT") or "7820"
    return int(raw)


def env_data(repo_dir: pathlib.Path) -> pathlib.Path:
    raw = load_dir_env(repo_dir).get("BOARD_DATA")
    p = pathlib.Path(raw) if raw else (repo_dir / "data")
    if not p.is_absolute():
        p = repo_dir / p
    return p.resolve()


def _creationflags(*, detached: bool = False) -> int:
    if os.name != "nt":
        return 0
    return (0x00000200 | NO_WINDOW) if detached else NO_WINDOW


def _git(cwd: pathlib.Path, *args: str, timeout: float = 60) -> tuple[int, str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    r = subprocess.run(
        ["git", *GIT_SAFE, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_creationflags(),
    )
    out = (r.stdout or "").strip() if r.returncode == 0 else ((r.stderr or "").strip() or (r.stdout or "").strip())
    return r.returncode, out


def _git_ok(cwd: pathlib.Path, *args: str, timeout: float = 60) -> str:
    rc, out = _git(cwd, *args, timeout=timeout)
    if rc != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {out}")
    return out


def _repo_state(repo_dir: pathlib.Path) -> dict[str, Any]:
    if not (repo_dir / ".git").exists():
        return {"git": False, "head": "", "branch": "", "dirty": False}
    head = _git(repo_dir, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    br = _git(repo_dir, "symbolic-ref", "--short", "-q", "HEAD")
    dirty = _git(repo_dir, "status", "--porcelain", "--untracked-files=no")
    return {
        "git": True,
        "head": head[1] if head[0] == 0 else "",
        "branch": br[1] if br[0] == 0 else "HEAD",
        "dirty": bool(dirty[0] == 0 and dirty[1]),
    }


def _http_get(port: int, path: str, timeout: float = 3.0, cookie: str = "") -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {"Host": f"127.0.0.1:{port}"}
        if cookie:
            headers["Cookie"] = cookie
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, body
    finally:
        conn.close()


def probe_board(port: int, timeout: float = 3.0) -> dict[str, Any]:
    """Probe GET /api/health and GET / (cookie handoff -> HTML) on 127.0.0.1:port."""
    st, _hdr, body = _http_get(port, "/api/health", timeout=timeout)
    if st != 200:
        raise RuntimeError(f"/api/health returned HTTP {st}")
    health = json.loads(body.decode("utf-8"))
    if not isinstance(health, dict) or health.get("ok") is not True:
        raise RuntimeError(f"/api/health returned unexpected payload: {health!r}")
    st_root, hdr_root, root_body = _http_get(port, "/", timeout=timeout)
    if st_root in (302, 303):
        cookie = (hdr_root.get("set-cookie") or "").split(";", 1)[0]
        if not cookie:
            raise RuntimeError("GET / redirect missing Set-Cookie")
        st_root, _hdr2, root_body = _http_get(port, "/", timeout=timeout, cookie=cookie)
    if st_root != 200 or not root_body:
        raise RuntimeError(f"GET / returned HTTP {st_root}")
    return {"health": health, "rootStatus": st_root, "rootBytes": len(root_body)}


def _tcp_open(port: int, timeout: float = 0.12) -> bool:
    """Fast loopback TCP check so cold starts avoid spawning netstat/powershell/lsof."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _has_pydantic(py_exe: str) -> bool:
    import importlib.util
    try:
        if pathlib.Path(py_exe).resolve() == pathlib.Path(sys.executable).resolve():
            return importlib.util.find_spec("pydantic") is not None
    except OSError:
        pass
    try:
        exe = pathlib.Path(py_exe).resolve()
        venv_root = exe.parent.parent
        if (venv_root / "Lib" / "site-packages" / "pydantic").is_dir():
            return True
        if any((p / "pydantic").is_dir() for p in venv_root.glob("lib/python*/site-packages")):
            return True
    except OSError:
        pass
    try:
        r = subprocess.run([py_exe, "-I", "-c", "import pydantic"], capture_output=True, text=True,
                           timeout=15, creationflags=_creationflags())
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find_python(repo_dir: pathlib.Path | None = None) -> list[str]:
    venv_py: pathlib.Path | None = None
    if repo_dir is not None:
        venv_py = repo_dir / ".venv" / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
        if venv_py.is_file() and _has_pydantic(str(venv_py)):
            return [str(venv_py)]
    # no usable .venv yet: make it from pyproject.toml/uv.lock first, so the board never runs on a stray Python
    if repo_dir is not None and venv_py is not None and shutil.which("uv") and (repo_dir / "pyproject.toml").is_file():
        with suppress(OSError, subprocess.SubprocessError):
            r = subprocess.run(
                ["uv", "sync", "--python", "3.11"],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=120,
                creationflags=_creationflags(),
            )
            if r.returncode == 0 and venv_py.is_file():
                return [str(venv_py)]
    if _has_pydantic(sys.executable):
        return [sys.executable]
    if shutil.which("uv"):
        with suppress(OSError, subprocess.SubprocessError):
            r = subprocess.run(["uv", "python", "find", "3.11"], capture_output=True, text=True,
                               timeout=30, creationflags=_creationflags())
            found = (r.stdout or "").strip().splitlines()
            if r.returncode == 0 and found:
                return [found[0]]
    return [sys.executable]


def _proc_listening_pids(port: int) -> list[int]:
    """Pure-stdlib Linux /proc fallback when lsof and ss are unavailable."""
    target_hex = f"{int(port):04X}"
    inodes: set[str] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        path = pathlib.Path(table)
        if not path.is_file():
            continue
        with suppress(OSError):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
                cols = line.split()
                if len(cols) >= 10 and cols[3] == "0A" and cols[1].endswith(":" + target_hex):
                    inodes.add(cols[9])
    if not inodes:
        return []
    targets = {f"socket:[{inode}]" for inode in inodes}
    pids: set[int] = set()
    proc_root = pathlib.Path("/proc")
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        fd_dir = entry / "fd"
        with suppress(OSError):
            for fd in fd_dir.iterdir():
                with suppress(OSError):
                    if os.readlink(fd) in targets:
                        pids.add(int(entry.name))
                        break
    return sorted(pids)


def _listening_pids(port: int) -> list[int]:
    if os.name == "nt":
        suffix = f":{int(port)}"
        try:
            r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                               timeout=10, creationflags=_creationflags())
            if r.returncode == 0:
                pids: set[int] = set()
                for line in (r.stdout or "").splitlines():
                    parts = line.split()
                    if (
                        len(parts) >= 5
                        and parts[0].upper() == "TCP"
                        and parts[1].endswith(suffix)
                        and parts[3].upper() == "LISTENING"
                        and parts[4].isdigit()
                    ):
                        pids.add(int(parts[4]))
                return sorted(pids)
        except (OSError, subprocess.SubprocessError):
            pass
        ps = (
            f"Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue "
            "| Select-Object -ExpandProperty OwningProcess -Unique"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                           timeout=15, creationflags=_creationflags())
        return sorted({int(x) for x in (r.stdout or "").split() if x.strip().isdigit()})
    if shutil.which("lsof"):
        r = subprocess.run(["lsof", "-tiTCP:" + str(int(port)), "-sTCP:LISTEN"], capture_output=True, text=True,
                           timeout=15)
        return sorted({int(x) for x in (r.stdout or "").split() if x.strip().isdigit()})
    if shutil.which("ss"):
        r = subprocess.run(["ss", "-H", "-tlnp", f"sport = :{int(port)}"], capture_output=True, text=True,
                           timeout=15)
        return sorted({int(m) for m in re.findall(r"pid=(\d+)", r.stdout or "")})
    if pathlib.Path("/proc/net/tcp").is_file():
        return _proc_listening_pids(port)
    return []


def _is_board_process(pid: int) -> bool:
    if os.name == "nt":
        ps = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' -ErrorAction SilentlyContinue).CommandLine"
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                           timeout=15, creationflags=_creationflags())
        cmd = (r.stdout or "").lower()
        return "server.py" in cmd or "board.selfupdate" in cmd
    proc_cmd = pathlib.Path(f"/proc/{int(pid)}/cmdline")
    if pathlib.Path("/proc").is_dir():
        try:
            cmdline = proc_cmd.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").lower()
            return "server.py" in cmdline or "board.selfupdate" in cmdline
        except OSError:
            return False
    if shutil.which("ps"):
        with suppress(OSError, subprocess.SubprocessError):
            r = subprocess.run(["ps", "-p", str(int(pid)), "-o", "args="], capture_output=True, text=True, timeout=10)
            cmdline = (r.stdout or "").lower()
            return "server.py" in cmdline or "board.selfupdate" in cmdline
    return False


def _scrubbed_env(repo_dir: pathlib.Path, *, port: int, data_dir: pathlib.Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in _BOARD_ENV_KEYS:
        env.pop(key, None)
    env.update(load_dir_env(repo_dir, include_os=False))
    env["BOARD_PORT"] = str(port)
    env["BOARD_DATA"] = str(data_dir)
    return env


def init_staging(
    staging_dir: pathlib.Path,
    *,
    source: str,
    port: int = 7821,
    branch: str = "staging",
    source_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Initialize an isolated staging checkout with its own data, settings, and .env."""
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"staging port must be between 1 and 65535, got {port}")
    staging_dir = staging_dir.resolve()
    data_dir = (staging_dir / "data").resolve()
    if source_dir is not None:
        src_resolved = source_dir.resolve()
        if staging_dir == src_resolved:
            raise ValueError("staging directory must differ from main directory")
        if data_dir == env_data(src_resolved):
            raise ValueError("staging BOARD_DATA must not match main BOARD_DATA")
        if port == env_port(src_resolved):
            raise ValueError(f"staging port {port} collides with main port")

    if not (staging_dir / ".git").exists():
        staging_dir.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["git", *GIT_SAFE, "clone", "--branch", branch, source, str(staging_dir)]
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=_creationflags())
        if r.returncode != 0:
            raise RuntimeError(f"git clone failed: {(r.stderr or r.stdout).strip()}")

    data_dir.mkdir(parents=True, exist_ok=True)
    for example_name, target_name in (("authority.example.md", "authority.md"), ("policy.example.json", "policy.json")):
        src_file = staging_dir / example_name
        dst_file = staging_dir / target_name
        if not dst_file.exists() and src_file.exists():
            shutil.copyfile(src_file, dst_file)

    settings_path = staging_dir / "board-settings.json"
    existed = settings_path.exists()
    if existed:
        settings_data = json.loads(settings_path.read_text(encoding="utf-8"))
        if not isinstance(settings_data, dict):
            settings_data = {}
    else:
        ex_path = staging_dir / "board-settings.example.json"
        settings_data = json.loads(ex_path.read_text(encoding="utf-8")) if ex_path.exists() else {}
    su = settings_data.get("self_update")
    if not isinstance(su, dict):
        settings_data["self_update"] = {"mode": "auto", "branch": branch}
    else:
        if not existed or "mode" not in su:
            su["mode"] = "auto"
        if not existed or "branch" not in su:
            su["branch"] = branch
    settings_path.write_text(json.dumps(settings_data, indent=2) + "\n", encoding="utf-8")

    env_lines = [
        "# Staging environment for Board (auto-generated by scripts/board_env.py)",
        f"BOARD_PORT={int(port)}",
        f"BOARD_DATA={data_dir}",
        f"BOARD_SETTINGS={settings_path}",
        f"BOARD_AUTHORITY={staging_dir / 'authority.md'}",
        f"BOARD_POLICY={staging_dir / 'policy.json'}",
        "BOARD_NO_BROWSER=1",
        "BOARD_PAGE_FROM_DISK=1",
        "BOARD_SELF_UPDATE=1",
    ]
    (staging_dir / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    if shutil.which("uv") and (staging_dir / "pyproject.toml").is_file():
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["uv", "sync", "--python", "3.11"], cwd=str(staging_dir), capture_output=True, text=True,
                           timeout=120, creationflags=_creationflags())
    return {
        "stagingDir": str(staging_dir),
        "branch": branch,
        "port": int(port),
        "dataDir": str(data_dir),
        "envFile": str(staging_dir / ".env"),
        "settingsFile": str(settings_path),
    }


def start_env(
    repo_dir: pathlib.Path,
    *,
    open_browser: bool = False,
    wait_s: float = 20.0,
    show_splash: bool = False,
) -> dict[str, Any]:
    repo_dir = repo_dir.resolve()
    if not (repo_dir / "server.py").is_file():
        raise RuntimeError(f"{repo_dir} is not a Board checkout (missing server.py); run init-staging first")
    port = env_port(repo_dir)
    data_dir = env_data(repo_dir)
    if _tcp_open(port):
        try:
            probe = probe_board(port, timeout=2.0)
            if open_browser:
                webbrowser.open(f"http://127.0.0.1:{port}/")
            return {"status": "already-running", "port": port, "dataDir": str(data_dir), **probe}
        except Exception as exc:
            raise RuntimeError(f"port {port} is already in use and did not answer /api/health: {exc}") from exc

    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "board-server.log"
    env = _scrubbed_env(repo_dir, port=port, data_dir=data_dir)
    env.setdefault("BOARD_NO_BROWSER", "1")
    py = _find_python(repo_dir)
    cmd = [*py, "-I", str(repo_dir / "server.py")]
    try:
        log_file = log_path.open("a", encoding="utf-8")
    except OSError:                  # held without sharing (an editor, a tail): as board/runs.server_log does
        log_path = logs_dir / f"board-server-{os.getpid()}-{int(time.time())}.log"
        log_file = log_path.open("a", encoding="utf-8")
    with log_file:
        proc = subprocess.Popen(
            cmd,
            cwd=str(repo_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=os.name != "nt",
            creationflags=_creationflags(detached=True),
        )
    _SPAWNED[proc.pid] = proc
    splash_done: Any = None
    splash_result: dict[str, Any] = {}
    splash_thread: Any = None
    if show_splash and os.environ.get("BOARD_NO_SPLASH") != "1":
        import threading
        splash_done = threading.Event()
        if str(repo_dir) not in sys.path:
            sys.path.insert(0, str(repo_dir))

        def _run_splash() -> None:
            with suppress(Exception):
                from board.launcher import SplashApp
                SplashApp(port).run_until(splash_done, splash_result)

        splash_thread = threading.Thread(target=_run_splash, daemon=True, name="board-env-splash")
        splash_thread.start()
    deadline = time.monotonic() + wait_s
    last_err: Exception | None = None
    poll_s = 0.05
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _SPAWNED.pop(proc.pid, None)
                tail = ""
                if log_path.is_file():
                    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    tail = " | " + " / ".join(lines[-5:]) if lines else ""
                err_msg = f"server exited early ({proc.returncode}); check {log_path}{tail}"
                splash_result["error"] = err_msg
                raise RuntimeError(err_msg)
            try:
                if _tcp_open(port, timeout=0.2):
                    probe = probe_board(port, timeout=2.0)
                    if open_browser:
                        webbrowser.open(f"http://127.0.0.1:{port}/")
                    return {"status": "started", "pid": proc.pid, "port": port, "dataDir": str(data_dir), **probe}
            except Exception as exc:
                last_err = exc
            time.sleep(poll_s)
            poll_s = min(0.15, poll_s + 0.01)
        stop_env(repo_dir, wait_s=5.0)
        err_msg = f"board on port {port} did not become healthy within {wait_s}s: {last_err}"
        splash_result["error"] = err_msg
        raise RuntimeError(err_msg)
    finally:
        if splash_done is not None:
            splash_done.set()
        if splash_thread is not None:
            splash_thread.join(timeout=1.0)


def stop_env(repo_dir: pathlib.Path, *, wait_s: float = 10.0) -> dict[str, Any]:
    repo_dir = repo_dir.resolve()
    port = env_port(repo_dir)
    pids = _listening_pids(port)
    stopped: list[int] = []
    for pid in pids:
        if not _is_board_process(pid):
            raise RuntimeError(f"refusing to stop PID {pid} on port {port}: not a Board server process")
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10,
                           creationflags=_creationflags())
        else:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
        proc = _SPAWNED.pop(pid, None)
        if proc is not None:
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        stopped.append(pid)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and _listening_pids(port):
        time.sleep(0.2)
    if _listening_pids(port):
        raise RuntimeError(f"port {port} is still listening after stopping {stopped}")
    return {"status": "stopped" if stopped else "not-running", "port": port, "pids": stopped}


def status_env(repo_dir: pathlib.Path) -> dict[str, Any]:
    repo_dir = repo_dir.resolve()
    port = env_port(repo_dir)
    data_dir = env_data(repo_dir)
    git_info = _repo_state(repo_dir)
    pids = _listening_pids(port)
    out: dict[str, Any] = {
        "dir": str(repo_dir),
        "port": port,
        "dataDir": str(data_dir),
        "pids": pids,
        "git": git_info,
        "running": False,
    }
    if pids:
        try:
            probe = probe_board(port, timeout=2.0)
            out["running"] = True
            out.update(probe)
        except Exception as exc:
            out["probeError"] = str(exc)
    return out


def _syntax_check(repo_dir: pathlib.Path) -> None:
    py = _find_python(repo_dir)
    r = subprocess.run([*py, "-I", "-m", "py_compile", str(repo_dir / "server.py")], capture_output=True, text=True,
                       creationflags=_creationflags())
    if r.returncode != 0:
        raise RuntimeError(f"py_compile failed: {(r.stderr or r.stdout).strip()}")
    js = repo_dir / "static" / "board.js"
    node = shutil.which("node")
    if js.is_file() and node:
        rj = subprocess.run([node, "--check", str(js)], capture_output=True, text=True, creationflags=_creationflags())
        if rj.returncode != 0:
            raise RuntimeError(f"node --check static/board.js failed: {(rj.stderr or rj.stdout).strip()}")


def update_staging(
    staging_dir: pathlib.Path,
    *,
    ref: str = "origin/staging",
    allow_main: bool = False,
    restart: bool = False,
    check_only: bool = False,
) -> dict[str, Any]:
    staging_dir = staging_dir.resolve()
    port = env_port(staging_dir)
    if port == 7820 and not allow_main:
        raise RuntimeError("refusing update-staging on port 7820 (main); pass --allow-main only if intentional")
    state = _repo_state(staging_dir)
    if not state["git"]:
        raise RuntimeError(f"{staging_dir} is not a git repository")
    _git_ok(staging_dir, "fetch", "origin")
    if state["dirty"]:
        if check_only:
            return {"status": "dirty-preserved", "head": state["head"], "branch": state["branch"]}
        raise RuntimeError(f"{staging_dir} has uncommitted tracked changes; commit/stash before updating or keep editing live")

    old_head = state["head"]
    if ref in ("origin/staging", "origin/main"):
        target_branch = ref.split("/", 1)[1]
        if state["branch"] != target_branch:
            rc_local, _ = _git(staging_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{target_branch}")
            if rc_local == 0:
                _git_ok(staging_dir, "checkout", target_branch)
            else:
                _git_ok(staging_dir, "checkout", "-b", target_branch, "--track", ref)
        _git_ok(staging_dir, "merge", "--ff-only", ref)
    else:
        rc_local, _ = _git(staging_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{ref}")
        if rc_local == 0:
            _git_ok(staging_dir, "checkout", ref)
        else:
            rc_remote, _ = _git(staging_dir, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{ref}")
            spec = f"origin/{ref}" if rc_remote == 0 else ref
            target = _git_ok(staging_dir, "rev-parse", "--verify", f"{spec}^{{commit}}")
            _git_ok(staging_dir, "checkout", "--detach", target)
    _syntax_check(staging_dir)
    new_head = _git_ok(staging_dir, "rev-parse", "--verify", "HEAD^{commit}")
    restarted: dict[str, Any] | None = None
    if restart and _listening_pids(port):
        stop_env(staging_dir)
        restarted = start_env(staging_dir)
    return {
        "status": "updated" if old_head != new_head else "current",
        "oldHead": old_head,
        "newHead": new_head,
        "ref": ref,
        "restarted": restarted,
    }


def _promotion_commit_on_main(main_dir: pathlib.Path, main_head: str, target_sha: str) -> str:
    """Resolve the fast-forward target on origin/main that integrates target_sha.

    Walks origin/main's first-parent history after main_head and returns the earliest commit
    that contains target_sha. For a fast-forward promotion, that commit is target_sha itself;
    for a Trunk merge-commit promotion (staging -> main), it is the promotion merge commit.
    """
    if target_sha == main_head:
        return target_sha
    rc_line, out = _git(main_dir, "rev-list", "--first-parent", "--reverse", f"{main_head}..origin/main")
    if rc_line == 0:
        for commit in out.split():
            if commit == target_sha or _git(main_dir, "merge-base", "--is-ancestor", target_sha, commit)[0] == 0:
                return commit
    return target_sha


def promote(
    staging_dir: pathlib.Path,
    main_dir: pathlib.Path,
    *,
    target: str = "",
    allow_unpushed: bool = False,
    restart: bool = False,
) -> dict[str, Any]:
    staging_dir = staging_dir.resolve()
    main_dir = main_dir.resolve()
    if staging_dir == main_dir:
        raise ValueError("staging and main directories must be different")
    st_state = _repo_state(staging_dir)
    if not st_state["git"] or not st_state["head"]:
        raise RuntimeError(f"staging {staging_dir} is not a git repository with a commit")
    if not target:
        if st_state["dirty"]:
            raise RuntimeError(f"staging {staging_dir} has uncommitted tracked changes; commit & verify first")
        target_sha = st_state["head"]
    else:
        target_sha = _git_ok(staging_dir, "rev-parse", "--verify", f"{target}^{{commit}}")

    main_state = _repo_state(main_dir)
    if not main_state["git"] or not main_state["head"]:
        raise RuntimeError(f"main {main_dir} is not a git repository with a commit")
    if main_state["branch"] != "main":
        raise RuntimeError(f"main {main_dir} is on {main_state['branch']!r}, not 'main'")
    if main_state["dirty"]:
        raise RuntimeError(f"main {main_dir} has uncommitted tracked changes")

    _git_ok(main_dir, "fetch", "origin", "main")
    promote_sha = target_sha
    if not allow_unpushed:
        rc_origin, _ = _git(main_dir, "merge-base", "--is-ancestor", target_sha, "origin/main")
        if rc_origin != 0:
            raise RuntimeError(
                f"target {target_sha[:7]} is not on origin/main; merge the staging -> main promotion PR through Trunk first or pass --allow-unpushed"
            )
        promote_sha = _promotion_commit_on_main(main_dir, main_state["head"], target_sha)
    else:
        rc_obj, _ = _git(main_dir, "cat-file", "-e", f"{target_sha}^{{commit}}")
        if rc_obj != 0:
            _git_ok(main_dir, "fetch", str(staging_dir), target_sha)

    rc_ff, _ = _git(main_dir, "merge-base", "--is-ancestor", main_state["head"], promote_sha)
    if rc_ff != 0:
        raise RuntimeError(f"cannot fast-forward main ({main_state['head'][:7]}) to {promote_sha[:7]}")

    old_main = main_state["head"]
    if old_main != promote_sha:
        _git_ok(main_dir, "merge", "--ff-only", promote_sha)
        try:
            _syntax_check(main_dir)
        except Exception:
            _git(main_dir, "reset", "--hard", old_main)
            raise
    new_main = _git_ok(main_dir, "rev-parse", "--verify", "HEAD^{commit}")

    restart_note = "none"
    if restart:
        main_port = env_port(main_dir)
        main_pids = _listening_pids(main_port)
        if main_pids:
            ps_script = main_dir / "scripts" / "restart-when-idle.ps1"
            if os.name == "nt" and ps_script.is_file():
                ps_env = _scrubbed_env(main_dir, port=main_port, data_dir=env_data(main_dir))
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_script), "-OldPid", str(main_pids[0])],
                    cwd=str(main_dir),
                    env=ps_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=_creationflags(detached=True),
                )
                restart_note = f"scheduled-idle-restart (pid {main_pids[0]})"
            else:
                restart_note = "running; restart from Board Settings menu when idle"

    return {
        "status": "promoted" if old_main != new_main else "current",
        "oldMain": old_main,
        "newMain": new_main,
        "restart": restart_note,
    }


def _resolve_dir(raw: str) -> pathlib.Path:
    return pathlib.Path(raw).expanduser().resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-staging", help="Create or configure an isolated staging checkout")
    p_init.add_argument("staging_dir", help="Target staging directory (e.g. C:\\ai\\_experiments\\board-staging)")
    p_init.add_argument("--source", default="https://github.com/osnova-gmbh/board.git", help="Git clone source URL or path")
    p_init.add_argument("--source-dir", default=None, help="Main checkout path to guard against port/data collision")
    p_init.add_argument("--port", type=int, default=7821, help="Listening port for staging (default: 7821)")
    p_init.add_argument("--branch", default="staging", help="Initial branch to clone (default: staging)")

    p_start = sub.add_parser("start", help="Start a Board environment and wait for /api/health + /")
    p_start.add_argument("--dir", default=".", help="Board directory")
    p_start.add_argument("--open", action="store_true", help="Open browser after healthy startup")
    p_start.add_argument("--splash", action="store_true", help="Show Board-styled animated splash until ready")
    p_start.add_argument("--wait-s", type=float, default=20.0, help="Startup wait timeout in seconds")

    p_stop = sub.add_parser("stop", help="Stop the Board server bound to this directory's configured port")
    p_stop.add_argument("--dir", default=".", help="Board directory")
    p_stop.add_argument("--wait-s", type=float, default=10.0, help="Stop wait timeout in seconds")

    p_status = sub.add_parser("status", help="Show git, port, data dir, and /api/health status")
    p_status.add_argument("--dir", default=".", help="Board directory")

    p_upd = sub.add_parser("update-staging", help="Fetch origin/staging or switch branch in staging")
    p_upd.add_argument("--dir", default=".", help="Staging Board directory")
    p_upd.add_argument("--ref", default="origin/staging", help="Git ref or branch to test (default: origin/staging)")
    p_upd.add_argument("--allow-main", action="store_true", help="Allow running against port 7820")
    p_upd.add_argument("--restart", action="store_true", help="Restart staging if currently running")
    p_upd.add_argument("--check-only", action="store_true", help="Report dirty local state instead of failing")

    p_prom = sub.add_parser("promote", help="Fast-forward Main from verified Staging commit")
    p_prom.add_argument("--staging", required=True, help="Staging Board directory")
    p_prom.add_argument("--main", required=True, help="Main Board directory")
    p_prom.add_argument("--target", default="", help="Optional commit/ref in staging (default: staging HEAD)")
    p_prom.add_argument("--allow-unpushed", action="store_true", help="Allow promoting a local commit not yet on origin/main")
    p_prom.add_argument("--restart", action="store_true", help="Schedule idle-aware restart on Windows if Main is running")

    args = parser.parse_args(argv)
    if args.cmd == "init-staging":
        res = init_staging(
            _resolve_dir(args.staging_dir),
            source=args.source,
            port=args.port,
            branch=args.branch,
            source_dir=_resolve_dir(args.source_dir) if args.source_dir else None,
        )
    elif args.cmd == "start":
        res = start_env(_resolve_dir(args.dir), open_browser=args.open, wait_s=args.wait_s, show_splash=args.splash)
    elif args.cmd == "stop":
        res = stop_env(_resolve_dir(args.dir), wait_s=args.wait_s)
    elif args.cmd == "status":
        res = status_env(_resolve_dir(args.dir))
    elif args.cmd == "update-staging":
        res = update_staging(
            _resolve_dir(args.dir),
            ref=args.ref,
            allow_main=args.allow_main,
            restart=args.restart,
            check_only=args.check_only,
        )
    elif args.cmd == "promote":
        res = promote(
            _resolve_dir(args.staging),
            _resolve_dir(args.main),
            target=args.target,
            allow_unpushed=args.allow_unpushed,
            restart=args.restart,
        )
    else:
        raise ValueError(f"unknown command: {args.cmd}")
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
