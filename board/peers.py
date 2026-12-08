"""Who is on the other end of a request: the operating system says which process holds the client's end of the
connection, and the board knows the processes of the agent runs it started. A request from a process that descends
from a running agent run is that thread's agent, whatever cookie it carries.

A process an agent starts and then leaves (a double fork, `start`, `setsid`, `nohup … &`) loses its parent: its
chain then ends at a parent that is gone (Windows) or at the system's reaper (Linux: pid 1 or a systemd user
manager, WSL's relay). While runs are going, such a loose process that started after the oldest of them counts as an agent too
(UNKNOWN). So does a request whose process can't be found or read while runs are going.

No sign-in and nothing for the user: the browser is never a child of an agent run, and it hangs from a desktop
process that started before the runs (Windows: explorer, which also passes when it restarted later). Windows
(iphlpapi + toolhelp) and Linux (/proc); on any other system the answer is None and the board does what it did
before this check existed.

Known limit: an agent can have a process started for it by something that was already running: the shell
(explorer), a scheduled task, a service, WMI. The command hook brings the usual ways to the user (machine setup),
and it cards calls to the board's routes other than the two that are open to agents (board/policy.py); that hook
is a speed bump, not a wall."""
import os
import pathlib
import sys
from typing import Any

MAX_DEPTH = 64
SUPPORTED = sys.platform == "win32" or sys.platform.startswith("linux")
UNKNOWN = "?"          # an agent, but which thread's can't be said: refused wherever an agent is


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


def _win_image(pid: int) -> str:
    """The full path of a process's program (Windows), or "" where it can't be read."""
    if sys.platform != "win32":
        return ""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)                                  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        return buf.value if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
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


def _started(pid: int) -> int | None:
    if sys.platform == "win32":
        return _win_started(pid)
    got = _linux_parent(pid)
    return got[1] if got else None


def _shell(pid: int) -> bool:
    """The Windows desktop itself (explorer from the Windows folder): it restarts now and then, and the browser hangs
    from it. An agent can't put a program into the Windows folder."""
    windir = os.environ.get("SystemRoot") or r"C:\Windows"
    return _win_image(pid).lower() == os.path.join(windir, "explorer.exe").lower()


def _loose(chain: list[int]) -> int | None:
    """The process in chain that lost its parent (its parent is gone, or it hangs from the system's reaper), or None
    when the chain goes back to a process that is still its parent all the way."""
    if sys.platform == "win32":
        procs = _win_processes()
        top = chain[-1]
        if top not in procs:
            return top                               # the caller itself is gone
        parent = procs[top][0]
        if not parent or parent == top:
            return None                              # the system's own first processes
        return top                                   # the chain stopped below a parent that is gone (or reused)
    for i, p in enumerate(chain):
        up = _linux_parent(p)
        if up is None:
            return p
        if up[0] in (0, 1):
            return p if up[0] == 1 else None
        try:
            comm = pathlib.Path(f"/proc/{up[0]}/comm").read_text().strip()
        except OSError:
            return p
        if comm in ("systemd", "init") or comm.startswith("Relay("):
            return p                                 # a reaper (a user manager, WSL's per-session relay) adopted p
        if i == len(chain) - 1:
            return p                                 # the chain stopped below a parent that started later (reused)
    return None


def agent_of(client_port: int, server_port: int, roots: dict[int, str]) -> str | None:
    """Which thread's agent made this request: its thread id; UNKNOWN for a process that came loose from its parent
    after a run started, or that can't be looked up while runs are going; "" when it comes from no agent run; None
    on a system this can't look at (then the board does what it did before)."""
    if not SUPPORTED:
        return None
    pid = owner(client_port, server_port)
    chain = ancestry(pid) if pid else None
    if not chain:
        return UNKNOWN if roots else ""
    for p in chain:
        if p in roots:
            return roots[p]
    if not roots or os.getpid() in chain:
        return ""                                    # the board's own helpers, and anything when no run is going
    loose = _loose(chain)
    if loose is None:
        return ""
    since = [t for t in (_started(r) for r in roots) if t is not None]
    began = _started(loose)
    if began is None:
        return UNKNOWN
    if since and began < min(since):
        return ""                                    # loose since before any running run began: not theirs
    if sys.platform == "win32" and _shell(loose):
        return ""
    return UNKNOWN
