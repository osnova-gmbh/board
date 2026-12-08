"""Who is on the other end of a request: the operating system says which process holds the client's end of the
connection, and the board knows the processes of the agent runs it started. A request from a process that descends
from a running agent run is that thread's agent, whatever cookie it carries.

No sign-in and nothing for the user: the browser is never a child of an agent run, so the page works as before.
When the lookup can't tell (an unknown system, a failed call), the answer is None and the board does what it did
before this check existed. Windows (iphlpapi + toolhelp) and Linux (/proc); anything else answers None.

Known limit: an agent can start a process outside its own tree (a scheduled task, a service). That is a step the
command hook already brings to the user (machine setup), and the hook also cards any call to the board's own routes
other than the two that are open to agents (board/policy.py, BOARD_API)."""
import os
import pathlib
import sys
from typing import Any

MAX_DEPTH = 64


def _win_tcp_owner(client_port: int, server_port: int) -> int | None:
    """The process that owns the client's end of a 127.0.0.1 connection to server_port (Windows)."""
    if sys.platform != "win32":
        return None
    import ctypes
    import socket
    from ctypes import wintypes

    class Row(ctypes.Structure):
        _fields_ = [("state", wintypes.DWORD), ("local_addr", wintypes.DWORD), ("local_port", wintypes.DWORD),
                    ("remote_addr", wintypes.DWORD), ("remote_port", wintypes.DWORD), ("pid", wintypes.DWORD)]

    get = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    size = wintypes.DWORD(0)
    for _try in range(4):
        buf = ctypes.create_string_buffer(max(size.value, 4))
        ret = get(buf, ctypes.byref(size), False, socket.AF_INET, 5, 0)     # 5: TCP_TABLE_OWNER_PID_ALL
        if ret == 0:
            break
        if ret != 122:                                                       # 122: the buffer was too small: again
            return None
    else:
        return None
    n = wintypes.DWORD.from_buffer(buf).value
    rows = (Row * n).from_buffer(buf, ctypes.sizeof(wintypes.DWORD))
    for r in rows:
        if r.pid and socket.ntohs(r.local_port & 0xFFFF) == client_port and socket.ntohs(r.remote_port & 0xFFFF) == server_port:
            return int(r.pid)
    return None


def _win_processes() -> dict[int, tuple[int, int | None]]:
    """pid -> (parent pid, creation time) of every process (Windows). The time is None where it can't be read."""
    if sys.platform != "win32":
        return {}
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.OpenProcess.restype = wintypes.HANDLE
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)                              # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return {}
    out: dict[int, tuple[int, int | None]] = {}
    try:
        e = Entry()
        e.dwSize = ctypes.sizeof(Entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), None)
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


def _win_started(pid: int) -> int | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)                                  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(h, *(ctypes.byref(t) for t in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        k32.CloseHandle(h)


def _linux_tcp_owner(client_port: int, server_port: int) -> int | None:
    """The process that owns the client's end of a 127.0.0.1 connection to server_port (Linux, /proc)."""
    inode = ""
    try:
        lines = pathlib.Path("/proc/net/tcp").read_text().splitlines()[1:]
    except OSError:
        return None
    for ln in lines:
        f = ln.split()
        if len(f) < 10:
            continue
        local, remote = f[1].split(":"), f[2].split(":")
        if int(local[1], 16) == client_port and int(remote[1], 16) == server_port:
            inode = f[9]
            break
    if not inode or inode == "0":
        return None
    want = f"socket:[{inode}]"
    for d in pathlib.Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            for fd in (d / "fd").iterdir():
                if os.readlink(fd) == want:
                    return int(d.name)
        except OSError:
            continue
    return None


def _linux_parent(pid: int) -> tuple[int, int] | None:
    """(parent pid, start time in clock ticks) from /proc/<pid>/stat."""
    try:
        raw = pathlib.Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    rest = raw[raw.rfind(")") + 2:].split()       # the name in (…) may hold spaces: fields after it
    try:
        return int(rest[1]), int(rest[19])        # field 4 (ppid) and field 22 (starttime)
    except (IndexError, ValueError):
        return None


def owner(client_port: int, server_port: int) -> int | None:
    """The process on the other end of a connection to the board, or None when this system can't say."""
    try:
        if sys.platform == "win32":
            return _win_tcp_owner(client_port, server_port)
        if sys.platform.startswith("linux"):
            return _linux_tcp_owner(client_port, server_port)
    except Exception:
        return None
    return None


def ancestry(pid: int) -> list[int] | None:
    """pid and its parents, nearest first, or None when this system can't say. A parent that started after its child
    is not its parent (the real one ended and its number was given to a newer process): the chain stops there."""
    try:
        if sys.platform == "win32":
            procs = _win_processes()
            if not procs:
                return None
            chain, cur, seen = [pid], pid, {pid}
            started = _win_started(pid)
            while len(chain) < MAX_DEPTH and cur in procs:
                parent = procs[cur][0]
                if not parent or parent in seen:
                    break
                p_started = _win_started(parent)
                if started is not None and p_started is not None and p_started > started:
                    break
                chain.append(parent)
                seen.add(parent)
                cur, started = parent, p_started
            return chain
        if sys.platform.startswith("linux"):
            chain, cur, seen = [pid], pid, {pid}
            me = _linux_parent(pid)
            if me is None:
                return None
            started = me[1]
            while len(chain) < MAX_DEPTH:
                got = _linux_parent(cur)
                if not got or not got[0] or got[0] in seen:
                    break
                up = _linux_parent(got[0])
                if up is None or up[1] > started:
                    break
                chain.append(got[0])
                seen.add(got[0])
                cur, started = got[0], up[1]
            return chain
    except Exception:
        return None
    return None


def run_roots(state: dict[str, Any], procs: dict[str, Any]) -> dict[int, str]:
    """The process of every agent run that is going: pid -> thread id."""
    roots: dict[int, str] = {}
    for tid, t in (state.get("threads") or {}).items():
        if t.get("run") == "running" and isinstance(t.get("pid"), int) and t["pid"] > 0:
            roots[t["pid"]] = tid
    for tid, p in procs.items():
        pid = getattr(p, "pid", None)
        if isinstance(pid, int) and pid > 0:
            roots[pid] = tid
    return roots


def agent_of(client_port: int, server_port: int, roots: dict[int, str]) -> str | None:
    """Which thread's agent made this request: its thread id; "" when it comes from no agent run; None when this
    system can't say (then the board does what it did before)."""
    pid = owner(client_port, server_port)
    if pid is None:
        return None
    chain = ancestry(pid)
    if chain is None:
        return None
    for p in chain:
        if p in roots:
            return roots[p]
    return ""
