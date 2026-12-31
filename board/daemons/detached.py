"""Launch agents with file-backed streams and inspect their OS identity."""

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from functools import cache
from pathlib import Path


@dataclass(frozen=True)
class DetachedProcessInfo:
    pid: int
    start_ns: int
    log_path: str
    scope_unit: str
    detached_mode: str


@dataclass(frozen=True)
class ProcessLiveness:
    pid: int
    expected_start_ns: int | None
    alive: bool | None
    current_start_ns: int | None
    cpu_ticks: int | None
    reason: str


@cache
def systemd_user_scope_available() -> bool:
    """Check the actual user bus and scope permissions once per launcher."""
    if not sys.platform.startswith("linux") or not shutil.which("systemd-run"):
        return False
    try:
        return subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", "/bin/true"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=False,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _linux_stat(pid: int) -> tuple[int, int, bool]:
    if sys.platform == "win32":
        raise NotImplementedError
    # comm can contain spaces, newlines and parentheses. The suffix starts at field 3.
    fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
    start = int(fields[19]) * 1_000_000_000 // os.sysconf("SC_CLK_TCK")
    return start, int(fields[11]) + int(fields[12]), fields[0] in (b"Z", b"X")


def read_process_start_ns(pid: int) -> int | None:
    """OS identity in nanoseconds, comparable only on the same host and boot."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(wintypes.HANDLE(handle), *(ctypes.byref(t) for t in times)):
                return None
            creation, exit_time = times[0], times[1]
            if exit_time.dwLowDateTime or exit_time.dwHighDateTime:
                return None
            stamp = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            # Convert 100 ns FILETIME since 1601 to Unix ns so it fits SQLite INTEGER.
            return (stamp - 116_444_736_000_000_000) * 100
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    if sys.platform.startswith("linux"):
        try:
            return _linux_stat(pid)[0]
        except (OSError, IndexError, ValueError):
            return None
    return None


def read_process_cpu_ticks(pid: int) -> int | None:
    if sys.platform.startswith("linux"):
        try:
            return _linux_stat(pid)[1]
        except (OSError, IndexError, ValueError):
            return None
    return None


def _gone(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER
        try:
            return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 0
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)  # existence check only
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        pass
    return False


def inspect_process(pid: int, expected_start_ns: int | None = None) -> ProcessLiveness:
    start = ticks = None
    exited = False
    if not 0 < pid <= 0x7FFFFFFF:
        return ProcessLiveness(pid, expected_start_ns, None, None, None, "invalid_pid")
    if sys.platform.startswith("linux"):
        try:
            start, ticks, exited = _linux_stat(pid)
        except (OSError, IndexError, ValueError):
            exited = _gone(pid)
    elif sys.platform == "win32":
        start = read_process_start_ns(pid)
        exited = start is None and _gone(pid)

    alive: bool | None
    if exited:
        alive, reason = False, "exited"
    elif start is None:
        alive, reason = None, "unreadable"
    elif expected_start_ns is not None and start != expected_start_ns:
        alive, reason = False, "pid_reused"
    else:
        alive, reason = True, "running"
    return ProcessLiveness(pid, expected_start_ns, alive, start, ticks, reason)


def spawn_detached(
    args: Sequence[str], *, cwd: str | Path, log_path: str | Path,
    env: Mapping[str, str] | None = None, prompt: str | None = None,
    scope_name: str | None = None, prefer_systemd_scope: bool = True,
) -> DetachedProcessInfo:
    if not args or isinstance(args, str) or str(args[0]).rstrip(" .").lower().endswith((".cmd", ".bat")):
        raise ValueError("Expected an executable argument vector without batch scripts")
    if sys.platform != "win32" and not sys.platform.startswith("linux"):
        raise NotImplementedError("Detached identity requires Linux or Windows")

    child_env = {k: v for k, v in (os.environ if env is None else env).items() if k.upper() != "NOTIFY_SOCKET"}
    command = list(args)
    unit = ""
    mode = "setsid"
    flags = 0
    breakaway = 0x01000000
    if sys.platform == "win32":
        flags = 0x00000200 | 0x08000000 | 0x00004000 | breakaway
        mode = "win32_breakaway"
    elif prefer_systemd_scope and systemd_user_scope_available():
        name = (scope_name or f"board-agent-{uuid.uuid4().hex}").removesuffix(".scope")
        unit = (re.sub(r"[^a-zA-Z0-9_-]", "-", name).strip("-")[:200] or uuid.uuid4().hex) + ".scope"
        command = ["systemd-run", "--user", "--scope", "--quiet", "--unit", unit, "--collect", "--", *command]
        mode = "systemd_scope"

    path = Path(log_path).absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        output = stack.enter_context(path.open("a", encoding="utf-8"))
        source = None
        if prompt is not None:
            source = stack.enter_context(tempfile.TemporaryFile())
            source.write(prompt.encode("utf-8"))
            source.seek(0)

        def launch(creationflags: int) -> subprocess.Popen[bytes]:
            return subprocess.Popen(
                command, cwd=cwd, env=child_env, close_fds=True,
                stdin=source if source is not None else subprocess.DEVNULL,
                stdout=output, stderr=output, start_new_session=sys.platform != "win32",
                creationflags=creationflags,
            )

        try:
            child = launch(flags)
        except OSError as exc:
            if sys.platform != "win32" or getattr(exc, "winerror", None) != 5:
                raise
            child = launch(flags & ~breakaway)
            mode = "win32_group"
        start = read_process_start_ns(child.pid)

    # Reap direct children while the launcher lives. No pipe or job ties their lifetime to ours.
    threading.Thread(target=child.wait, daemon=True).start()
    if start is None:
        raise RuntimeError(f"Cannot establish identity for launched PID {child.pid}; inspect {path} before retrying")
    return DetachedProcessInfo(child.pid, start, str(path), unit, mode)


def terminate_detached(pid: int, expected_start_ns: int | None = None, *, grace_s: float = 3.0) -> bool:
    """Explicit cancellation. Pin the observed identity across the grace period."""
    if pid in (1, os.getpid()):
        return False
    state = inspect_process(pid, expected_start_ns)
    if state.alive is not True or state.current_start_ns is None:
        return False
    start = state.current_start_ns
    try:
        if sys.platform == "win32":
            return subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False,
            ).returncode == 0

        for sig, timeout in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 1.0)):
            group = os.getpgid(pid) == pid != os.getpgrp()
            check = inspect_process(pid, start)
            if check.alive is not True:
                return check.reason == "exited"
            (os.killpg if group else os.kill)(pid, sig)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                check = inspect_process(pid, start)
                if check.alive is not True:
                    return check.alive is False
                time.sleep(0.025)
    except ProcessLookupError:
        return inspect_process(pid, start).alive is False
    except OSError:
        return False
    return inspect_process(pid, start).alive is False


def tail_log_chunk(log_path: Path, offset: int, *, max_bytes: int = 65536) -> tuple[list[str], int]:
    """Return UTF-8 records without terminators. Retry with a larger budget for oversized records."""
    if offset < 0 or max_bytes <= 0:
        raise ValueError("Expected nonnegative offset and positive max_bytes")
    try:
        with log_path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(max_bytes)
    except FileNotFoundError:
        return [], offset
    end = data.rfind(b"\n") + 1
    lines = [line.removesuffix(b"\r").decode("utf-8", errors="replace") for line in data[:end].split(b"\n")[:-1]]
    return lines, offset + end
