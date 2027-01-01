"""The memory side of the board's housekeeping (board/housekeeping.py holds the registry, the log and the schedule).

Each job looks at this PC through a Host (the real one runs Docker, WSL, PowerShell and reads the process table; the
tests give a fake one) and returns what it did, or with dry=True what it would do:

- docker-vm-cache: when Docker's WSL VM holds far more private memory than its containers use, and most of the rest is
  Linux page cache, drop that cache inside the docker-desktop distro (`sync; echo 1 > /proc/sys/vm/drop_caches`). It
  never stops a container. Settings the VM itself runs with (.wslconfig) are the owner's: the job writes a
  recommendation, never the change.
- docker-leftovers: exited containers, dangling images, unused build cache and anonymous volumes used by no container,
  each only once the owner that started it is finished and it is old enough. Named volumes never.
- orphan-processes: python, node, claude, codex, pi and antigravity processes whose parent is gone, that this board
  started (proven by their command line) for a thread that is done or no longer on the board, older than 30 minutes.
- finished-tests: pytest and Playwright processes and browsers whose test run ended, and test boards of done threads.
- kernel-memory: the kernel's non-paged pool; above 4 GB one log line and one note a day. Report only.

Hard limits, in code (everything else is a judgement the docstrings explain):
- an owner is proven or the thing is left and listed: when the board's threads can't be read, every owner is unknown;
- nothing of a thread that is not done, of a live run, of an interactive Claude session or of the Claude app;
- a process only when this board's own marks say it started it; never this board's own process;
- nothing whose name, labels or command line names a protected system (PROTECTED, plus housekeeping.protect in
  board-settings.json): the customer invoice processor and its scheduled tasks are never touched."""
from __future__ import annotations

import datetime as _dt
import functools
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from .core import config
from .engines.caps import AGY, ANTIGRAVITY, CLAUDE, CODEX, PI

GB = 1024 ** 3
MB = 1024 ** 2

# customer systems and their scheduled tasks: never stopped, removed, enabled or otherwise touched (hard limit)
PROTECTED = ("cogit-invoice", "lexware", "invoice-processor", "invoice_processor", "invoice processor")

AGENT_NAMES = ("python", "pythonw", "node", CLAUDE, CODEX, PI, ANTIGRAVITY, AGY)
ORPHAN_AGE_S = 30 * 60
TEST_AGE_S = 10 * 60
CONTAINER_AGE_S = 10 * 60
VOLUME_AGE_S = 10 * 60
IMAGE_AGE_S = 60 * 60
BUILD_CACHE_UNTIL = "24h"
VM_MIN_EXCESS_GB = 8.0          # the VM holds at least this much more than its containers use
VM_MIN_CACHE_GB = 2.0           # and Linux counts at least this much as page cache (what drop_caches frees)
POOL_LIMIT_GB = 4.0
DOCKER_DISTRO = "docker-desktop"
DROP_CACHES = "sync; echo 1 > /proc/sys/vm/drop_caches"

# drivers known to leak non-paged pool on such PCs: VPN and network tunnels, the Hyper-V switch WSL uses, Defender
DRIVER_SUSPECTS = (
    ("network or VPN tunnel", re.compile(r"(?i)^(?!ras|ndis).*(wintun|wireguard|openvpn|ovpn|\btap\d|tap-?windows|vpn|tunnel)")),
    ("Hyper-V virtual switch", re.compile(r"(?i)^vms|vmswitch|vmsproxy|hvsocket|vmbus")),
    ("Defender", re.compile(r"(?i)^wd(filter|nisdrv|boot)$|mpsdrv|mpkslx")),
)


# ---- the machine ----------------------------------------------------------------------------------------------------

@dataclass
class Proc:
    pid: int
    ppid: int
    name: str
    cmd: str
    started: float | None          # epoch seconds, None where it can't be read
    exe: str = ""
    mem: int = 0                   # bytes it holds (working set)


_WIN_PROCS = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$rows = foreach ($p in Get-CimInstance Win32_Process) {
    $born = if ($p.CreationDate) { ([DateTimeOffset]$p.CreationDate).ToUnixTimeSeconds() } else { $null }
    [pscustomobject]@{pid=$p.ProcessId; ppid=$p.ParentProcessId; name=$p.Name; cmd=$p.CommandLine;
        exe=$p.ExecutablePath; born=$born; mem=$p.WorkingSetSize}
}
ConvertTo-Json -InputObject @($rows) -Compress
"""


class Host:
    """This PC as the jobs see it. Every method fails soft: None or a non-zero code, never an exception."""

    windows = sys.platform == "win32"

    def now(self) -> float:
        return time.time()

    def run(self, argv: list[str], timeout: float = 120) -> tuple[int, str]:
        try:
            r = subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                               creationflags=config.NO_WINDOW if self.windows else 0)
        except (OSError, subprocess.SubprocessError) as e:
            return 127, f"{type(e).__name__}: {e}"
        return r.returncode, (r.stdout or "") + ("" if r.returncode == 0 else (r.stderr or ""))

    def powershell(self, script: str, timeout: float = 120) -> tuple[int, str]:
        return self.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout)

    def processes(self) -> list[Proc] | None:
        """Every process, or None when the table can't be read."""
        if self.windows:
            code, out = self.powershell(_WIN_PROCS)
            if code != 0:
                return None
            try:
                rows = json.loads(out.lstrip("\ufeff") or "[]")
            except ValueError:
                return None
            got = []
            for r in rows if isinstance(rows, list) else [rows]:
                if isinstance(r, dict) and isinstance(r.get("pid"), int):
                    got.append(Proc(r["pid"], int(r.get("ppid") or 0), str(r.get("name") or ""), str(r.get("cmd") or ""),
                                    float(r["born"]) if isinstance(r.get("born"), (int, float)) else None,
                                    str(r.get("exe") or ""), int(r.get("mem") or 0)))
            return got
        if sys.platform.startswith("linux"):
            return _linux_processes()
        return None

    def stop(self, pid: int) -> bool:
        """Stops the process and what it started; True when it is gone."""
        try:
            if self.windows:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=60,
                               creationflags=config.NO_WINDOW)
            else:
                os.kill(pid, 15)
                end = time.monotonic() + 3
                while time.monotonic() < end and _alive(pid):
                    time.sleep(0.1)
                if _alive(pid):
                    os.kill(pid, 9)
        except (OSError, subprocess.SubprocessError):
            pass
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if not _alive(pid):
                return True
            time.sleep(0.1)
        return False


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, int(pid))                     # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return bool(ctypes.GetLastError() == 5)  # type: ignore[attr-defined]  # access denied: it is there
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259    # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _linux_processes() -> list[Proc] | None:
    if sys.platform == "win32":
        return None
    try:
        btime = next(float(line.split()[1]) for line in pathlib.Path("/proc/stat").read_text().splitlines()
                     if line.startswith("btime"))
        tick = float(os.sysconf("SC_CLK_TCK"))
        page = int(os.sysconf("SC_PAGE_SIZE"))
    except (OSError, StopIteration, ValueError):
        return None
    got = []
    for d in pathlib.Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            stat = (d / "stat").read_text()
            name = stat[stat.index("(") + 1:stat.rindex(")")]
            rest = stat[stat.rindex(")") + 2:].split()
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
            try:
                exe = os.readlink(d / "exe")
            except OSError:
                exe = ""
            got.append(Proc(int(d.name), int(rest[1]), name, cmd, btime + int(rest[19]) / tick, exe, int(rest[21]) * page))
        except (OSError, ValueError, IndexError):
            continue
    return got


# ---- what the jobs know about the board ------------------------------------------------------------------------------

@dataclass
class Ctx:
    """What a job knows: this PC, the board's threads (None: they couldn't be read, so no owner is proven), the board's
    data and own folder, the processes a running board has going, and the settings."""
    host: Host
    threads: dict[str, dict[str, Any]] | None
    data: pathlib.Path = field(default_factory=lambda: config.DATA)
    here: pathlib.Path = field(default_factory=lambda: config.HERE)
    live_runs: dict[int, str] = field(default_factory=dict)          # pid -> thread of every run that is going
    busy: set[str] = field(default_factory=set)                      # threads whose run is going (store.procs)
    settings: dict[str, Any] = field(default_factory=dict)
    in_board: bool = False                                           # the board's own process runs the job
    log: Callable[[dict[str, Any]], None] | None = None              # one line per action (housekeeping.record)
    only_owner: str = ""                                             # a bounded run: act only on what this owner left

    def finished(self, tid: str) -> bool | None:
        """True: done or no longer on the board; False: not done; None: the threads can't be read."""
        if self.threads is None:
            return None
        t = self.threads.get(tid)
        if t is None:
            return True
        return t.get("status") == "done" and t.get("run") != "running" and tid not in self.busy

    def protect(self) -> tuple[str, ...]:
        extra = self.settings.get("protect")
        return PROTECTED + tuple(str(p).casefold() for p in (extra if isinstance(extra, list) else []) if str(p).strip())

    def protected(self, *texts: str) -> str:
        """The protected name one of the texts holds, or ""."""
        low = " ".join(t for t in texts if t).casefold()
        return next((p for p in self.protect() if p in low), "")

    def num(self, key: str, default: float) -> float:
        v = self.settings.get(key)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else default


def norm(text: str) -> str:
    """A path or command line for comparing: lower case, forward slashes, JSON escapes undone."""
    return re.sub(r"/+", "/", (text or "").replace("\\", "/")).casefold()


def _under(path: str, folder: str) -> bool:
    p, f = norm(path).rstrip("/"), norm(folder).rstrip("/")
    return bool(f) and (p == f or p.startswith(f + "/"))


def _too_wide(folder: str, ctx: Ctx) -> bool:
    """A thread folder that holds the board itself, the home folder or a drive root proves nothing about an owner."""
    f = norm(folder).rstrip("/")
    return (not f or f.count("/") < 2 or _under(str(ctx.here), f) or f == norm(str(pathlib.Path.home())).rstrip("/"))


def folder_owner(paths: Iterable[str], ctx: Ctx, worktrees_only: bool = False) -> str:
    """The thread whose own folder (the longest one) holds one of the paths, or "". Cloud threads have no folder here."""
    best = ("", 0)
    texts = [norm(p) for p in paths if p]
    for tid, t in (ctx.threads or {}).items():
        if t.get("cloud"):
            continue
        wt = t.get("localWorktree")
        folders = [str(wt.get("path") or "")] if isinstance(wt, dict) else []
        if not worktrees_only:
            folders.append(str(t.get("cwd") or ""))
        for f in folders:
            if _too_wide(f, ctx):
                continue
            nf = norm(f).rstrip("/")
            if any(p == nf or p.startswith(nf + "/") or nf + "/" in p or p.endswith(" " + nf) for p in texts) and len(nf) > best[1]:
                best = (tid, len(nf))
    return best[0]


def _thread_key(raw: str, ctx: Ctx) -> str:
    return next((tid for tid in (ctx.threads or {}) if tid.casefold() == raw.casefold()), raw.upper())


def process_owner(p: Proc, ctx: Ctx) -> tuple[str, str]:
    """(thread, how) for a process this board started, ("", "") when its own marks don't say so:
    - the board's hook settings in a Claude run's command line: `--board-data <this data>` ... `--board-thread T1`;
    - a runner's run file in this board's data: <data>/runs/T1-<run>/run.json;
    - a command line that names the worktree the board made for a thread (localWorktree)."""
    cmd = norm(p.cmd)
    data = norm(str(ctx.data)).rstrip("/")
    m = re.search(r"--board-thread[^a-z0-9]{1,8}([a-z][a-z0-9_]*)", cmd)
    if m and data and re.search(r"--board-data[^a-z0-9]{1,8}" + re.escape(data) + r"/?(?=[\"' ,;]|$)", cmd):
        return _thread_key(m.group(1), ctx), "hook"
    m = re.search(re.escape(data + "/runs/") + r"([a-z][a-z0-9_]*?)-[0-9a-f]{6,}/", cmd) if data else None
    if m:
        return _thread_key(m.group(1), ctx), "run-folder"
    tid = folder_owner([p.cmd], ctx, worktrees_only=True)
    return (tid, "worktree") if tid else ("", "")


def _stem(name: str) -> str:
    n = name.casefold()
    return n[:-4] if n.endswith(".exe") else n


def _is_agent_name(name: str) -> bool:
    s = _stem(name)
    return s in AGENT_NAMES or bool(re.fullmatch(r"python[0-9.]*w?", s))


def claude_app(p: Proc) -> bool:
    """The Claude desktop app, any of its helper processes, or an interactive Claude session (no -p): never touched."""
    exe, cmd = norm(p.exe), norm(p.cmd)
    if "anthropicclaude" in exe or "/windowsapps/" in exe or "/claude.app/" in exe or "--type=" in cmd:
        return _stem(p.name) == CLAUDE or CLAUDE in exe
    if _stem(p.name) == CLAUDE or re.search(r"(^|/)claude(\.exe)?\"?(\s|$)", cmd):
        return not re.search(r"(^|\s)(-p|--print)(\s|=|$)", cmd)
    return False


@dataclass
class Table:
    procs: dict[int, Proc]
    windows: bool = sys.platform == "win32"

    def parent_gone(self, p: Proc) -> bool:
        """Its parent ended: no such process, or the number went to a newer one (Linux: it was handed to init)."""
        if p.ppid == 0 or (p.ppid == 1 and not self.windows):
            return True
        parent = self.procs.get(p.ppid)
        if parent is None:
            return True
        return bool(parent.started is not None and p.started is not None and parent.started > p.started + 1)

    def descendants(self, roots: Iterable[int]) -> set[int]:
        kids: dict[int, list[int]] = {}
        for q in self.procs.values():
            kids.setdefault(q.ppid, []).append(q.pid)
        out, todo = set(), list(roots)
        while todo:
            cur = todo.pop()
            if cur in out:
                continue
            out.add(cur)
            todo.extend(kids.get(cur, []))
        return out

    def ancestors(self, pid: int) -> set[int]:
        out, cur = set(), self.procs.get(pid)
        while cur is not None and cur.pid not in out:
            out.add(cur.pid)
            parent = self.procs.get(cur.ppid)
            if parent is None or (parent.started and cur.started and parent.started > cur.started + 1):
                break
            cur = parent
        return out


def _never(ctx: Ctx, table: Table) -> set[int]:
    """Processes no job touches: this one and its whole chain and tree, every live run and what it started."""
    me = os.getpid()
    return table.ancestors(me) | table.descendants([me, *ctx.live_runs])


def _hours(s: float) -> str:
    return f"{s / 3600:.1f} h" if s >= 3600 else f"{s / 60:.0f} min"


# ---- results ---------------------------------------------------------------------------------------------------------

def result(job: str, dry: bool) -> dict[str, Any]:
    return {"job": job, "dry": dry, "actions": [], "left": [], "notes": [], "error": "", "freedBytes": 0}


def act(ctx: Ctx, res: dict[str, Any], dry: bool, item: dict[str, Any], do: Callable[[], tuple[bool, int, str]]) -> None:
    """One action: listed in a dry run; otherwise done, and its decision-log line written whatever came of it. A run
    limited to one owner (only_owner) leaves everything else, also what has no owner."""
    if ctx.only_owner and str(item.get("owner") or "") != ctx.only_owner:
        leave(res, item, f"not {ctx.only_owner}'s (this run is limited to it)")
        return
    if dry:
        res["actions"].append({**item, "would": True})
        return
    try:
        ok, freed, detail = do()
    except Exception as e:                                # an action that breaks never breaks the job
        ok, freed, detail = False, 0, f"{type(e).__name__}: {e}"
    line = {**item, "ok": ok, "freedBytes": freed, **({"detail": detail[:300]} if detail else {})}
    res["actions"].append(line)
    res["freedBytes"] += freed if ok else 0
    if ctx.log:
        ctx.log({"job": res["job"], "action": line})


def leave(res: dict[str, Any], item: dict[str, Any], why: str) -> None:
    res["left"].append({**item, "why": why})


# ---- docker-vm-cache -------------------------------------------------------------------------------------------------

_SIZE = re.compile(r"(?i)^\s*([0-9.]+)\s*([kmgt]?i?b)?")
_UNITS = {"b": 1, "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3, "tb": 1000 ** 4, "kib": 1024, "mib": MB, "gib": GB,
          "tib": 1024 ** 4, "k": 1000, "": 1}


def size_bytes(text: str) -> int:
    m = _SIZE.match(text or "")
    if not m:
        return 0
    return int(float(m.group(1)) * _UNITS.get((m.group(2) or "").casefold(), 1))


def _json_lines(text: str) -> list[dict[str, Any]]:
    out = []
    for line in (text or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _json_any(text: str) -> list[dict[str, Any]]:
    try:
        got = json.loads((text or "").lstrip("\ufeff") or "[]")
    except ValueError:
        return []
    return [r for r in (got if isinstance(got, list) else [got]) if isinstance(r, dict)]


def docker_up(host: Host) -> bool:
    code, _ = host.run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=30)
    return code == 0


def vm_private(host: Host) -> int | None:
    """Private bytes Windows gives the WSL VM (vmmemWSL; vmmem on older WSL)."""
    code, out = host.powershell("Get-Process vmmemWSL,vmmem -ErrorAction SilentlyContinue | "
                                "Select-Object Name,PrivateMemorySize64 | ConvertTo-Json -Compress; exit 0", 60)
    rows = _json_any(out) if code == 0 else []      # (exit 0: the missing older name alone sets the exit code)
    vals = [int(r.get("PrivateMemorySize64") or 0) for r in rows]
    return max(vals) if vals else None


def meminfo(host: Host) -> dict[str, int]:
    code, out = host.run(["wsl", "-d", DOCKER_DISTRO, "cat", "/proc/meminfo"], timeout=60)
    got: dict[str, int] = {}
    for line in out.splitlines() if code == 0 else []:
        k, _, v = line.partition(":")
        if v.strip().endswith("kB"):
            try:
                got[k.strip()] = int(v.split()[0]) * 1024
            except ValueError:
                continue
    return got


def containers_use(host: Host) -> int | None:
    code, out = host.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=120)
    if code != 0:
        return None
    return sum(size_bytes(str(r.get("MemUsage") or "").split("/")[0]) for r in _json_lines(out))


def docker_vm_cache(ctx: Ctx, dry: bool) -> dict[str, Any]:
    res = result("docker-vm-cache", dry)
    host = ctx.host
    if not host.windows:
        res["notes"].append("not a Windows PC: no WSL VM to look at")
        return res
    private = vm_private(host)
    if private is None:
        res["notes"].append("the WSL VM is not running")
        return res
    if not docker_up(host):
        res["notes"].append("Docker is not running")
        return res
    used = containers_use(host)
    info = meminfo(host)
    if used is None or not info:
        res["error"] = "couldn't read the containers' memory or the VM's meminfo"
        return res
    cache = info.get("Cached", 0) + info.get("Buffers", 0)
    free_in_vm = info.get("MemFree", 0)
    excess = private - used
    res["measured"] = {"vmPrivateBytes": private, "containersBytes": used, "pageCacheBytes": cache,
                       "vmFreeBytes": free_in_vm, "vmTotalBytes": info.get("MemTotal", 0)}
    if free_in_vm > 4 * GB and private > used + cache + 4 * GB:
        res["notes"].append(
            f"recommendation (the owner's setting, not changed): Linux counts {free_in_vm / GB:.1f} GB of the VM as free "
            f"while Windows still gives it {private / GB:.1f} GB; autoMemoryReclaim=gradual (or dropCache) in "
            "%UserProfile%\\.wslconfig lets Windows take freed memory back, and memory=<limit> caps the VM")
    item = {"do": "drop the page cache in the Docker VM", "target": DOCKER_DISTRO,
            "why": f"VM {private / GB:.1f} GB private, containers {used / GB:.1f} GB, page cache {cache / GB:.1f} GB"}
    min_excess, min_cache = ctx.num("vmMinExcessGb", VM_MIN_EXCESS_GB) * GB, ctx.num("vmMinCacheGb", VM_MIN_CACHE_GB) * GB
    if excess < min_excess or private < 2 * used or cache < min_cache:
        leave(res, item, f"not far enough above what the containers use (needs {min_excess / GB:.0f} GB more than them, "
                         f"twice their use, and {min_cache / GB:.0f} GB page cache)")
        return res

    def drop() -> tuple[bool, int, str]:
        code, out = host.run(["wsl", "-d", DOCKER_DISTRO, "-u", "root", "sh", "-c", DROP_CACHES], timeout=120)
        after = vm_private(host)
        return code == 0, max(0, private - after) if after is not None else 0, out.strip()

    act(ctx, res, dry, item, drop)
    return res


# ---- docker-leftovers ------------------------------------------------------------------------------------------------

def _ts(text: str) -> float | None:
    """Docker's times: RFC 3339 with nanoseconds ("2026-12-22T19:23:14.123456789Z") or "2026-12-22 20:23:14 +0100 CET"."""
    s = (text or "").strip()
    if not s or s.startswith("0001-"):
        return None
    m = re.match(r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?", s)
    if not m:
        return None
    tz = (m.group(3) or "Z").replace("Z", "+00:00")
    if len(tz) == 5:
        tz = tz[:3] + ":" + tz[3:]
    try:
        return _dt.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}{tz}").timestamp()
    except ValueError:
        return None


THREAD_TOKEN = re.compile(r"(?i)(?<![a-z0-9])board[-_.]?(t\d{1,6})(?![0-9])")     # board-T123: the board's own naming
CLAUDE_SCRATCH = re.compile(r"(?i)/temp/claude/s/([0-9a-z_-]+)/")


def docker_owner(labels: dict[str, str], names: Iterable[str], ctx: Ctx) -> tuple[str, bool | None, str]:
    """(owner, finished, how): the board thread a container (or image) belongs to, from its labels (board.thread), its
    compose project or container name (board-T123, a thread of this board), or the folder it came from (inside the
    worktree the board made for one thread; a project folder several threads and the owner share proves nothing).
    finished None: unknown owner, or one this board can't judge (left and listed)."""
    labels = {str(k): str(v) for k, v in (labels or {}).items()}
    tid = labels.get("board.thread", "").strip()
    if tid:
        key = _thread_key(tid, ctx)
        if ctx.threads is not None and key in ctx.threads:
            return key, ctx.finished(key), "label board.thread"
        return key, None, "label board.thread names no thread of this board"
    for text in (labels.get("com.docker.compose.project", ""), *names):
        for raw in THREAD_TOKEN.findall(text or ""):
            key = _thread_key(raw, ctx)
            if ctx.threads is not None and key in ctx.threads:
                return key, ctx.finished(key), "compose project or name"
    paths = [labels.get(k, "") for k in ("com.docker.compose.project.working_dir", "com.docker.compose.project.config_files",
                                         "com.docker.compose.project.environment_file")]
    tid = folder_owner(paths, ctx, worktrees_only=True)
    if tid:
        return tid, ctx.finished(tid), "the worktree the board made for it"
    shared = folder_owner(paths, ctx)
    if shared:          # a project folder threads (and the owner) share: it came from there, but who started it is open
        return "", None, f"it came from a project folder threads share ({shared}'s): who started it can't be told"
    session = labels.get("board.session", "")
    if not session:
        m = next((CLAUDE_SCRATCH.search(norm(p) + "/") for p in paths if p and CLAUDE_SCRATCH.search(norm(p) + "/")), None)
        session = f"claude session {m.group(1)}" if m else ""
    if session:
        return session, None, "a session's: whether it is finished can't be told"
    return "", None, "no owner in its labels, name or folder"


def _inspect(host: Host, kind: list[str], ids: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in range(0, len(ids), 50):
        code, text = host.run(["docker", *kind, "inspect", *ids[i:i + 50]], timeout=120)
        if code == 0:
            out.extend(_json_any(text))
    return out


def docker_leftovers(ctx: Ctx, dry: bool) -> dict[str, Any]:
    res = result("docker-leftovers", dry)
    host, now = ctx.host, ctx.host.now()
    if not docker_up(host):
        res["notes"].append("Docker is not running")
        return res
    if ctx.threads is None:
        res["notes"].append("the board's threads couldn't be read: no owner is proven, containers and images are left")

    # exited containers: only once their owner is finished, and 10 minutes after they ended
    code, text = host.run(["docker", "ps", "-a", "--filter", "status=exited", "--filter", "status=dead", "--format", "{{json .}}"])
    ids = [str(r.get("ID")) for r in _json_lines(text) if r.get("ID")] if code == 0 else []
    for c in _inspect(host, ["container"], ids):
        cid = str(c.get("Id") or "")[:12]
        name = str(c.get("Name") or "").lstrip("/")
        labels = (c.get("Config") or {}).get("Labels") or {}
        state = c.get("State") or {}
        item: dict[str, Any] = {"do": "remove exited container", "target": cid, "name": name}
        if state.get("Running") or str(state.get("Status")) not in ("exited", "dead"):
            continue
        guard = ctx.protected(name, json.dumps(labels), str((c.get("Config") or {}).get("Image") or ""))
        if guard:
            leave(res, item, f"a protected system's ({guard})")
            continue
        owner, finished, how = docker_owner(labels, [name], ctx)
        item["owner"] = owner or "unknown"
        ended = _ts(str(state.get("FinishedAt") or "")) or _ts(str(c.get("Created") or ""))
        if finished is not True:
            leave(res, item, "its owner is not finished" if finished is False else how)
            continue
        if ended is None or now - ended < ctx.num("containerAgeS", CONTAINER_AGE_S):
            leave(res, item, "ended less than 10 minutes ago")
            continue
        item["why"] = f"{owner} is finished ({how}), ended {_hours(now - ended)} ago"
        act(ctx, res, dry, item, functools.partial(_docker_do, host, ["rm", "-v", cid]))

    # dangling images: untagged leftovers of finished builds, older than an hour; not while a live owner's label is on
    # them, and never with force (an image a container still uses stays)
    code, text = host.run(["docker", "images", "--filter", "dangling=true", "--format", "{{json .}}"])
    ids = [str(r.get("ID")) for r in _json_lines(text) if r.get("ID")] if code == 0 else []
    for im in _inspect(host, ["image"], ids):
        iid = str(im.get("Id") or "").replace("sha256:", "")[:12]
        labels = (im.get("Config") or {}).get("Labels") or {}
        item = {"do": "remove dangling image", "target": iid, "bytes": int(im.get("Size") or 0)}
        guard = ctx.protected(json.dumps(labels), json.dumps(im.get("RepoDigests") or []))
        if guard:
            leave(res, item, f"a protected system's ({guard})")
            continue
        owner, finished, how = docker_owner(labels, [], ctx)
        created = _ts(str(im.get("Created") or ""))
        if owner and finished is not True:
            leave(res, item, "its owner is not finished" if finished is False else how)
            continue
        if created is None or now - created < ctx.num("imageAgeS", IMAGE_AGE_S):
            leave(res, item, "made less than an hour ago")
            continue
        item["owner"] = owner or "the build that made it (ended: the image lost its tag)"
        size = int(im.get("Size") or 0)
        act(ctx, res, dry, item, functools.partial(_docker_do, host, ["image", "rm", iid], size))

    # anonymous volumes no container uses, older than 10 minutes: nobody can attach one again. Named volumes never.
    code, text = host.run(["docker", "volume", "ls", "--filter", "dangling=true", "--format", "{{json .}}"])
    names = [str(r.get("Name")) for r in _json_lines(text) if r.get("Name")] if code == 0 else []
    for v in _inspect(host, ["volume"], names):
        name = str(v.get("Name") or "")
        labels = v.get("Labels") or {}
        item = {"do": "remove unused anonymous volume", "target": name[:12]}
        if "com.docker.volume.anonymous" not in labels or not re.fullmatch(r"[0-9a-f]{64}", name):
            continue                                       # a named volume: never, not even listed as a candidate
        guard = ctx.protected(json.dumps(labels))
        if guard:
            leave(res, item, f"a protected system's ({guard})")
            continue
        created = _ts(str(v.get("CreatedAt") or ""))
        if created is None or now - created < ctx.num("volumeAgeS", VOLUME_AGE_S):
            leave(res, item, "made less than 10 minutes ago")
            continue
        item["why"] = f"anonymous, used by no container, made {_hours(now - created)} ago"
        act(ctx, res, dry, item, functools.partial(_docker_do, host, ["volume", "rm", name]))

    # build cache: what no build uses and none used for a day (BuildKit keeps what a running build holds)
    code, text = host.run(["docker", "system", "df", "--format", "{{json .}}"])
    cache = next((r for r in _json_lines(text) if r.get("Type") == "Build Cache"), None) if code == 0 else None
    reclaim = size_bytes(str((cache or {}).get("Reclaimable") or "0"))
    if reclaim >= 100 * MB:
        item = {"do": "prune unused build cache", "target": f"unused for {BUILD_CACHE_UNTIL}", "bytes": reclaim,
                "why": f"{reclaim / GB:.1f} GB of build cache no build uses (some of it may be newer than a day and stays)"}
        act(ctx, res, dry, item, functools.partial(_docker_prune, host))
    return res


def _docker_do(host: Host, args: list[str], size: int = 0) -> tuple[bool, int, str]:
    code, out = host.run(["docker", *args], timeout=120)
    return code == 0, size if code == 0 else 0, out.strip()


def _docker_prune(host: Host) -> tuple[bool, int, str]:
    code, out = host.run(["docker", "builder", "prune", "-f", "--filter", f"until={BUILD_CACHE_UNTIL}"], timeout=600)
    m = re.search(r"(?i)total(?: reclaimed space)?:\s*([0-9.]+\s*[kmgt]?i?b)", out)
    return code == 0, size_bytes(m.group(1)) if m else 0, out.strip()[-300:]


# ---- orphan-processes and finished-tests -----------------------------------------------------------------------------

def _stop_item(ctx: Ctx, res: dict[str, Any], dry: bool, p: Proc, item: dict[str, Any]) -> None:
    def stop() -> tuple[bool, int, str]:
        again = {q.pid: q for q in (ctx.host.processes() or [])}
        now = again.get(p.pid)
        if now is None:
            return True, 0, "gone already"
        if now.started != p.started or now.cmd != p.cmd:
            return False, 0, "its number went to another process: not stopped"
        return ctx.host.stop(p.pid), p.mem, ""
    act(ctx, res, dry, item, stop)


def _proc_item(p: Proc, do: str) -> dict[str, Any]:
    return {"do": do, "target": p.pid, "name": p.name, "bytes": p.mem}


def _table(ctx: Ctx, res: dict[str, Any]) -> Table | None:
    procs = ctx.host.processes()
    if procs is None:
        res["error"] = "couldn't read the process table"
        return None
    return Table({p.pid: p for p in procs}, ctx.host.windows)


def orphan_processes(ctx: Ctx, dry: bool) -> dict[str, Any]:
    res = result("orphan-processes", dry)
    table = _table(ctx, res)
    if table is None:
        return res
    if ctx.threads is None:
        res["notes"].append("the board's threads couldn't be read: no owner is proven, nothing is stopped")
    never = _never(ctx, table)
    now = ctx.host.now()
    age_s = ctx.num("orphanAgeS", ORPHAN_AGE_S)
    for p in sorted(table.procs.values(), key=lambda q: q.pid):
        if not _is_agent_name(p.name) or p.pid in never or not table.parent_gone(p):
            continue
        if "server.py" in norm(p.cmd) or _is_test(p):
            continue                                       # test boards and tests: finished-tests and the disk cleanup
        item = _proc_item(p, "stop orphan process")
        if claude_app(p):
            leave(res, item, "the Claude app or an interactive Claude session")
            continue
        guard = ctx.protected(p.cmd, p.exe)
        if guard:
            leave(res, item, f"a protected system's ({guard})")
            continue
        tid, how = process_owner(p, ctx)
        if not tid:
            leave(res, item, "nothing says this board started it")
            continue
        item["owner"] = tid
        finished = ctx.finished(tid)
        if finished is not True:
            leave(res, item, "its thread is not done" if finished is False else "the threads can't be read")
            continue
        if p.started is None or now - p.started < age_s:
            leave(res, item, "younger than 30 minutes")
            continue
        item["why"] = f"its parent is gone, {tid} is {'done' if (ctx.threads or {}).get(tid) else 'no longer on the board'} " \
                      f"({how}), {_hours(now - p.started)} old"
        _stop_item(ctx, res, dry, p, item)
    return res


_PYTEST = re.compile(r"(?i)(-m\s+pytest\b|[/\\]pytest(\.exe)?\b|\bpy\.test\b|pytest-xdist|xdist[/\\]|execnet)")
_PLAYWRIGHT = re.compile(r"(?i)playwright")
_BROWSER = re.compile(r"(?i)^(chrome|chromium|headless_shell|msedge|firefox|webkit|pw_run|minibrowser)(\.exe)?$")
_DRIVER = re.compile(r"(?i)playwright\S*\s.*\brun-driver\b|\brun-driver\b.*playwright")
_AUTOMATION = re.compile(r"(?i)ms-playwright|playwright_[a-z]+dev_profile|playwright_firefoxdev|--remote-debugging-pipe")


def _is_test(p: Proc) -> bool:
    return bool(_PYTEST.search(p.cmd) or _PLAYWRIGHT.search(p.cmd) or _is_automation_browser(p))


def _is_automation_browser(p: Proc) -> bool:
    return bool(_BROWSER.match(p.name or "")) and bool(_AUTOMATION.search(p.cmd + " " + p.exe))


def finished_tests(ctx: Ctx, dry: bool) -> dict[str, Any]:
    """Test processes whose run ended: pytest and Playwright processes and automation browsers whose parent (the
    agent, the test runner or the Playwright driver) is gone, the root of each such tree only (stopping it takes what it
    started along). One whose thread is proven and finished goes; an automation browser whose driver is gone goes
    whoever started it (nothing can drive it again); a pytest nothing ties to a finished thread is left and listed.
    Inside the board, test boards (server.py) of done threads are stopped too (board/cleanup.py tells them)."""
    res = result("finished-tests", dry)
    table = _table(ctx, res)
    if table is None:
        return res
    never = _never(ctx, table)
    now = ctx.host.now()
    age_s = ctx.num("testAgeS", TEST_AGE_S)
    for p in sorted(table.procs.values(), key=lambda q: q.pid):
        if p.pid in never or not _is_test(p) or "server.py" in norm(p.cmd):
            continue
        if not table.parent_gone(p):
            continue                                       # its runner, agent or browser still runs: not a root, or still going
        browser = _is_automation_browser(p) or bool(_DRIVER.search(p.cmd))
        item = _proc_item(p, "stop finished test browser or driver" if browser else "stop finished test process")
        guard = ctx.protected(p.cmd, p.exe)
        if guard:
            leave(res, item, f"a protected system's ({guard})")
            continue
        if claude_app(p):
            leave(res, item, "the Claude app or an interactive Claude session")
            continue
        tid, how = process_owner(p, ctx)
        finished = ctx.finished(tid) if tid else None
        item["owner"] = tid or "unknown"
        if tid and finished is not True:
            leave(res, item, "its thread is not done" if finished is False else "the threads can't be read")
            continue
        if not tid and not browser:
            leave(res, item, "its parent is gone, but nothing ties it to a finished thread")
            continue
        if p.started is None or now - p.started < age_s:
            leave(res, item, "younger than 10 minutes")
            continue
        item["why"] = (f"its driver is gone, {_hours(now - p.started)} old" if not tid
                       else f"its parent is gone, {tid} is finished ({how}), {_hours(now - p.started)} old")
        _stop_item(ctx, res, dry, p, item)
    if ctx.in_board:
        _test_boards(ctx, res, dry)
    else:
        res["notes"].append("test boards (server.py) are judged inside the board, which knows its runs")
    return res


def _test_boards(ctx: Ctx, res: dict[str, Any], dry: bool) -> None:
    from . import cleanup, store
    with store.lock:
        state = json.loads(json.dumps({"threads": store.state.get("threads") or {}}))
    for b in cleanup.test_boards(state, cleanup.temp_root()):
        item = {"do": "stop test board", "target": b["pid"], "owner": b["thread"], "port": b.get("port")}
        if not b["stop"]:
            leave(res, item, "its thread is not done")
            continue
        item["why"] = b["stop"]

        def stop(b: dict[str, Any] = b) -> tuple[bool, int, str]:
            with store.lock:
                if b["thread"] in store.procs or not cleanup._why(store.state["threads"].get(b["thread"])):
                    return False, 0, "its thread runs again: left"
            return all(cleanup._stop(q, b["started"].get(q)) for q in b["pids"]), 0, ""
        act(ctx, res, dry, item, stop)


# ---- kernel-memory ---------------------------------------------------------------------------------------------------

_POOL = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
         "$m = Get-CimInstance Win32_PerfRawData_PerfOS_Memory; $o = Get-CimInstance Win32_OperatingSystem; "
         "$d = @(Get-CimInstance Win32_SystemDriver -Filter \"State='Running'\" | ForEach-Object { $_.Name + '|' + $_.DisplayName }); "
         "[pscustomobject]@{pool=$m.PoolNonpagedBytes; boot=([DateTimeOffset]$o.LastBootUpTime).ToUnixTimeSeconds(); drivers=$d} "
         "| ConvertTo-Json -Compress")


def suspects(drivers: Iterable[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for d in drivers:
        name = str(d).partition("|")[0]
        for kind, pat in DRIVER_SUSPECTS:
            if pat.search(name):
                out.setdefault(kind, []).append(name)
                break
    return out


def kernel_memory(ctx: Ctx, dry: bool, already_today: bool = False) -> dict[str, Any]:
    """Report only: the non-paged pool can't be freed by stopping processes (a leaking driver holds it); a reboot
    frees it. Above the limit, one line and one note a day name the drivers that usually leak it here."""
    res = result("kernel-memory", dry)
    if not ctx.host.windows:
        res["notes"].append("not a Windows PC: no non-paged pool to read")
        return res
    code, out = ctx.host.powershell(_POOL, 120)
    rows = _json_any(out) if code == 0 else []
    if not rows:
        res["error"] = "couldn't read the non-paged pool"
        return res
    pool, boot = int(rows[0].get("pool") or 0), rows[0].get("boot")
    drivers = rows[0].get("drivers") or []
    up = ctx.host.now() - float(boot) if isinstance(boot, (int, float)) else None
    res["measured"] = {"nonPagedPoolBytes": pool, "uptimeS": int(up) if up is not None else None}
    limit = ctx.num("poolLimitGb", POOL_LIMIT_GB) * GB
    if pool <= limit:
        return res
    found = suspects(drivers if isinstance(drivers, list) else [])
    named = "; ".join(f"{k}: {', '.join(sorted(set(v))[:6])}" for k, v in found.items()) or \
        "none of the usual ones (network/VPN tunnels, the Hyper-V switch, Defender) is loaded"
    note = (f"The kernel's non-paged pool holds {pool / GB:.1f} GB"
            + (f" after {up / 3600:.1f} h up" if up is not None else "")
            + f" (more than {limit / GB:.0f} GB): a driver leaks it, and stopping processes frees none of it. "
            f"Likely drivers: {named}. A reboot frees it; updating or removing the leaking driver keeps it from coming back.")
    res["notes"].append(note)
    item = {"do": "note the kernel memory to the owner", "target": "non-paged pool", "why": note}
    if already_today:
        leave(res, item, "noted already today")
        return res
    act(ctx, res, dry, item, lambda: (True, 0, ""))
    return res


JOBS: dict[str, Callable[..., dict[str, Any]]] = {
    "docker-vm-cache": docker_vm_cache,
    "docker-leftovers": docker_leftovers,
    "orphan-processes": orphan_processes,
    "finished-tests": finished_tests,
    "kernel-memory": kernel_memory,
}
