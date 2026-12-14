"""Who is on the other end of a request: the operating system says which process holds the client's end of the
connection, and the board knows the agent runs it started. A request from an agent run, or from anything it
started, is that thread's agent, whatever cookie it carries.

Every agent run is marked when it starts (runs.spawn): on Windows it starts in a job object of its own, and every
process it starts stays in that job, also one it cut loose (a double fork, `start`, Start-Process); on Linux it gets
MARK in its environment, which everything it starts inherits (setsid and nohup too). The marks count for as long as
such a process lives, also after its run ended. The user's browser carries none, so nothing changes for the
user: no sign-in, no question. Only a browser an agent run started itself (it opened a link while the browser was
closed) counts as that agent until it is closed: a program can drive a browser it starts, whatever its flags say.

Running runs are also found the old way, by walking the caller's parents up to a run's process. When the system
can't say who calls (a lookup fails, or the caller is not on this machine: a browser on Windows talking to a board
in WSL), the answer is None and the board does what it did before this check; only a permission question then
counts for nothing (board/web.py). Windows (iphlpapi, toolhelp, job objects) and Linux (/proc); anything else
answers None.

Known limits: a process that something already running starts for an agent (the Windows shell over COM, a
scheduled task, a service, WMI, a tmux server) carries no mark; a Linux process can start a program with an empty
environment; a program asking explicitly to leave its job may (so that tools which need it keep working); runs a
board started before its last restart keep only the parent walk on Windows. The command hook cards the usual ways
to do this (board/policy.py), as a speed bump, not a wall."""
import os
import pathlib
import secrets
import sys
import threading
import time
from typing import Any
from .. import config

MAX_DEPTH = 64
SUPPORTED = sys.platform == "win32" or sys.platform.startswith("linux")
UNKNOWN = "?"          # an agent, but which thread's can't be said: refused wherever an agent is
MARK = "BOARD_AGENT_RUN"
_jobs: dict[int, str] = {}           # Windows: job handle -> thread id, for every run this board started
_jobs_lock = threading.Lock()
_mark: dict[str, str] = {}           # data folder -> this board's part of the mark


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
            fds = list((d / "fd").iterdir())
        except OSError:
            continue                                  # another user's process, or one that just ended
        for fd in fds:
            # a descriptor closed since the listing is no reason to pass over the rest of this process: the caller's
            # own threads open and close connections all the time (a bridge polling for another card's answer)
            try:
                link = os.readlink(fd)
            except OSError:
                continue
            if link == want:
                return int(d.name)
    return HIDDEN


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
                if not parent or parent in seen or parent not in procs:
                    break                                # (a parent that ended is no part of the chain)
                p_started = _win_started(parent)
                if p_started is None or (started is not None and p_started > started):
                    break                                # unreadable (a protected process) or its number reused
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


HIDDEN = -1            # the connection is there, but its process hides who it is (Linux: not dumpable)


def started(pid: int) -> int | None:
    """When pid started (Windows: a FILETIME; Linux: clock ticks since boot), or None where it can't be read."""
    if sys.platform == "win32":
        return _win_started(pid)
    if sys.platform.startswith("linux"):
        got = _linux_parent(pid)
        return got[1] if got else None
    return None


def run_roots(state: dict[str, Any], procs: dict[str, Any]) -> dict[int, str]:
    """The process of every agent run that is going: pid -> thread id."""
    roots: dict[int, str] = {}
    for tid, t in (state.get("threads") or {}).items():
        if t.get("run") == "running" and isinstance(t.get("pid"), int) and t["pid"] > 0:
            if t.get("pidStarted") and started(t["pid"]) != t["pidStarted"]:
                continue                                 # its number now belongs to another process (after a reboot)
            roots[t["pid"]] = tid
    for tid, p in procs.items():
        pid = getattr(p, "pid", None)
        if isinstance(pid, int) and pid > 0:
            roots[pid] = tid
    return roots


def _token() -> str:
    """This board's own part of the mark (kept in its data folder, so it outlives a restart): a mark another board
    gave, say to the run this board's tests run in, says nothing here."""
    with _jobs_lock:
        if _mark.get(str(config.DATA)):
            return _mark[str(config.DATA)]                # read once: a later change on disk counts from a restart on
        f = config.DATA / "runtime" / "agent-mark"
        try:
            got = f.read_text(encoding="utf-8").strip()
        except OSError:
            got = ""
        if not got:
            got = secrets.token_hex(8)
            try:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(got, encoding="utf-8")
            except OSError:
                pass                                      # this board's runs are still marked, until a restart
        _mark[str(config.DATA)] = got
        return got


def mark_env(env: dict[str, str], tid: str) -> dict[str, str]:
    """The environment of an agent run, with its mark (Linux: everything the run starts inherits it)."""
    # BOARD_RUN_THREAD: which thread a test board an agent's tests start belongs to (board/cleanup.py; on every system)
    return {**env, MARK: f"{_token()}:{tid}", "BOARD_RUN_THREAD": tid}


def contain(proc: Any, tid: str) -> None:
    """Windows: put a just-started run (started suspended) into a job of its own, then let it go. Whatever happens
    here, the run is resumed: a run that can't be put into a job is still found by the parent walk."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    handle = getattr(proc, "_handle", None)
    try:
        job = k32.CreateJobObjectW(None, None)
        if job and handle:

            class Basic(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class Extended(ctypes.Structure):
                _fields_ = [("Basic", Basic), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]
            info = Extended()
            info.Basic.LimitFlags = 0x800                                    # JOB_OBJECT_LIMIT_BREAKAWAY_OK
            k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
            if k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(handle))):
                with _jobs_lock:
                    _jobs[int(job)] = tid
            else:
                k32.CloseHandle(wintypes.HANDLE(job))
    except Exception as e:                                                   # never in the way of the run itself
        print(f"couldn't put run {tid} into a job: {type(e).__name__}", flush=True)
    finally:
        if handle:
            if ctypes.WinDLL("ntdll").NtResumeProcess(wintypes.HANDLE(int(handle))):
                print(f"couldn't let run {tid} go after its start", flush=True)


def _win_job_of(pid: int) -> str | None:
    """The thread whose run's job holds pid ("" for none), or None when pid can't be opened."""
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
        found = ""
        with _jobs_lock:
            for job, tid in list(_jobs.items()):
                inside = wintypes.BOOL(False)
                if k32.IsProcessInJob(wintypes.HANDLE(h), wintypes.HANDLE(job), ctypes.byref(inside)) and inside.value:
                    found = tid
                    break
                acct = (ctypes.c_byte * 64)()       # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: ActiveProcesses at 40
                if k32.QueryInformationJobObject(wintypes.HANDLE(job), 1, acct, 64, None) and \
                        int.from_bytes(bytes(acct[40:44]), "little") == 0:
                    k32.CloseHandle(wintypes.HANDLE(job))           # nothing of that run lives any more
                    del _jobs[job]
        return found
    finally:
        k32.CloseHandle(h)


def _linux_mark(pid: int) -> str | None:
    try:
        env = pathlib.Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    for item in env.split(b"\0"):
        if item.startswith(MARK.encode() + b"="):
            token, _, tid = item.split(b"=", 1)[1].decode(errors="replace").partition(":")
            return (tid or UNKNOWN) if token == _token() else ""
    return ""


def marked(pid: int) -> str | None:
    """The thread whose run (or anything it started) pid is, by the run's mark; "" for none; None when unreadable."""
    if sys.platform == "win32":
        return _win_job_of(pid)
    if sys.platform.startswith("linux"):
        return _linux_mark(pid)
    return None


_seen: dict[tuple[int, int, frozenset[tuple[int, str]]], tuple[float, str]] = {}   # (pid, its start, runs) -> (when, answer)
_seen_lock = threading.Lock()
SEEN_FOR = 120.0          # s an answer for the same process stands (see agent_of)
SEEN_MAX = 256


def agent_of(client_port: int, server_port: int, roots: dict[int, str]) -> str | None:
    """Which thread's agent made this request: its thread id (UNKNOWN when its mark names none); "" when it comes from
    no agent run; None when the system can't say (then the board does what it did before).

    Who the process on the other end is takes the whole process table and a walk up it (0.1-1 s on a busy PC), and
    every click of the user's page asked again (13 Dec: a sent message took seconds). The connection's owner is looked up
    every time (a port is reused by other processes); what is remembered is the answer for that process: the same
    process id with the same start time (so not a new process that was given the number), the same set of agent runs,
    for SEEN_FOR seconds at most. A process's parents and its mark are fixed when it starts, so the answer for it
    can change only when the set of runs does, and then it is asked again. A failed lookup is never remembered."""
    if not SUPPORTED:
        return None
    try:
        pid = owner(client_port, server_port)
        if not pid or pid == HIDDEN:
            return None
        began = started(pid)
        key = (pid, began, frozenset(roots.items())) if began else None
        now = time.monotonic()
        if key:
            with _seen_lock:
                hit = _seen.get(key)
            if hit and now - hit[0] < SEEN_FOR:
                return hit[1]
        who = next((roots[p] for p in ancestry(pid) or [pid] if p in roots), None)
        if who is None:
            who = marked(pid)
            if who is None:
                # Windows: the process shuts the board out (its own access rules); browsers never do. Linux: environ
                # unreadable (not dumpable, as a browser's sandboxed processes are): can't tell, as before
                who = UNKNOWN if sys.platform == "win32" else None
        if key and who is not None:
            with _seen_lock:
                if len(_seen) >= SEEN_MAX:
                    _seen.clear()
                _seen[key] = (now, who)
        return who
    except Exception:
        return None


def explain(client_port: int, server_port: int, roots: dict[int, str]) -> dict[str, Any]:
    """What the lookup of agent_of finds for this connection, for the log of a refusal: the asking process, its
    ancestry (nearest first, at most 16), which of the parents are a run's process (pid -> thread id), and the run mark
    of the asking process. Fields the system can't say are left out."""
    out: dict[str, Any] = {}
    try:
        pid = owner(client_port, server_port)
        out["pid"] = pid
        if pid and pid != HIDDEN:
            chain = ancestry(pid) or [pid]
            out["chain"] = chain[:16]
            out["roots"] = {str(p): roots[p] for p in chain if p in roots}
            out["mark"] = marked(pid)
    except Exception as e:
        out["error"] = type(e).__name__
    return out
