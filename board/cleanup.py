"""The board cleans up after itself and its threads, once an hour (loop, started by app.main):

- test folders: board-* folders directly in the system's temp folder (tests and test boards make them) whose newest
  file is older than a day go, unless a thread that is not done (working, waiting on the user, paused, parked) names
  the folder, or a test board that is still running keeps its data there. Folders of done threads go once older than
  a day like any other.
- test boards: server.py processes other than this board. A test board writes board-test.json into its data folder
  when it starts in the temp folder (mark_test_board), with the thread whose run started it; older ones are found by
  their command line and told apart by the run's mark (board/peers.py) or the thread folder their server.py is in.
  One whose thread is done or no longer on the board is stopped; one nobody can be said to have started is left.

What is the board's own (T534's security review):
- a folder only when its name is one tempfile.mkdtemp gave it with a prefix the board's code or tests use (the prefix,
  then mkdtemp's 8 random characters: owned_name); any other board-* folder, however old, is left;
- a process only when it runs server.py, its start time can be read, and, for a marker, the marker names that same
  start time and a board holds the lock of the marker's data folder (a marker written for another process's number
  is not believed); right before the stop the start time is read again, so a number that went to another process
  meanwhile is not stopped.

Temp cleanup never touches the live data folder (config.DATA), the board's own folder, anything that is not such
a folder directly in the temp folder, or a symbolic link/junction. Separately, the hourly loop asks cloudturns to
compact only its owned old request receipts, retaining permanent replay identities and decision audit.

Each round that did something writes one line to data/cleanup.jsonl and the board's output: what went and how much
it freed. totals() sums them for the stats page."""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from . import appdata, config, peers, store

EVERY_S = 3600
FIRST_AFTER_S = 300          # the first round: a few minutes after the start, not in the start's own rush
OLDER_THAN_S = 86400
PREFIX = "board-"
MARKER = "board-test.json"
LOG = config.DATA / "cleanup.jsonl"
_lock = threading.Lock()


def temp_root() -> pathlib.Path:
    return pathlib.Path(tempfile.gettempdir())


def _inside(p: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def _real(p: pathlib.Path) -> pathlib.Path:
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def _is_link(p: pathlib.Path) -> bool:
    try:
        return p.is_symlink() or bool(getattr(p, "is_junction", lambda: False)()) or \
            (os.name == "nt" and bool(getattr(os.lstat(p), "st_file_attributes", 0) & 0x400))   # a reparse point
    except (OSError, AttributeError):
        return True                                       # can't tell: leave it


# Which board-* folders are the board's own: a folder tempfile.mkdtemp made with a prefix the board's code or its tests
# use: that prefix (read from the code, so a new test's folders count at once) and the 8 characters mkdtemp adds.
# Anything else named board-* (another program's, the user's own) is not touched, however old.
PREFIX_RE = re.compile(r"""prefix=["'](board-[A-Za-z0-9_.-]+)["']""")
MKDTEMP_TAIL = re.compile(r"[a-z0-9_]{8}")
_prefixes: list[str] = []


def owned_prefixes() -> list[str]:
    """The literal board-* prefixes of every mkdtemp/TemporaryDirectory in the board's code and its tests, longest
    first (read once)."""
    if not _prefixes:
        found = {"board-testrun-", "board-test-settings-", "board-sig-"}
        for folder in (config.HERE / "board", config.HERE / "tests", config.HERE / "scripts"):
            for f in folder.rglob("*.py") if folder.is_dir() else []:
                try:
                    found.update(PREFIX_RE.findall(f.read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    continue
        _prefixes[:] = sorted(found, key=len, reverse=True)
    return _prefixes


def owned_name(name: str) -> bool:
    """A name mkdtemp gave a board folder: one of the board's prefixes, then exactly mkdtemp's 8 random characters."""
    return any(name.startswith(p) and MKDTEMP_TAIL.fullmatch(name[len(p):]) for p in owned_prefixes())


def protected() -> list[pathlib.Path]:
    """Folders the cleanup never removes nor removes anything around: the live data folder and the board's own."""
    return [_real(config.DATA), _real(config.HERE)]


def is_test_data(data: pathlib.Path | None = None) -> bool:
    """A board whose data folder lies in the temp folder is a test board."""
    root = _real(temp_root())
    target = _real(data or config.DATA)
    if _inside(target, root):
        return True
    # When a test session redirects TEMP to <outer_tmp>/board-testrun-XXXXXXXX mid-collection,
    # test modules imported earlier still live directly under <outer_tmp>.
    if owned_name(root.name) and _inside(target, root.parent):
        return True
    return False


# ---- test boards -----------------------------------------------------------------------------------------------------

def mark_test_board() -> None:
    """At a test board's start: board-test.json in its data folder says which process it is and which thread's run
    started it (BOARD_RUN_THREAD, which every agent run carries: peers.mark_env). The live board never writes one."""
    if not is_test_data():
        return
    me = os.getpid()
    info = {"pid": me, "started": peers.started(me), "port": config.PORT, "thread": os.environ.get("BOARD_RUN_THREAD", ""),
            "at": store.now(), "data": str(config.DATA)}
    try:
        (config.DATA / MARKER).write_text(json.dumps(info), encoding="utf-8")
    except OSError:
        pass


def _lock_held(folder: pathlib.Path) -> bool:
    """A board runs on this data folder: its board.lock is locked (board/app.py lock_data). Never creates the file."""
    lock = folder / "board.lock"
    try:
        if not lock.is_file():
            return False
    except OSError:
        return True                                       # can't probe folder: treat as held/in-use
    try:
        f = open(lock, "r+", encoding="utf-8")
    except OSError:
        return True                                       # (Windows: open refused while the board holds it)
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return False                                      # it could be locked here: no board holds it
    except OSError:
        return True
    finally:
        f.close()


def _markers(root: pathlib.Path) -> dict[int, dict[str, Any]]:
    """pid -> board-test.json of test boards whose data lies in a board-* folder in the temp folder (two levels down
    at most: a test run's own folder holds the boards of its tests)."""
    out: dict[int, dict[str, Any]] = {}
    for pat in (f"{PREFIX}*/{MARKER}", f"{PREFIX}*/*/{MARKER}", f"{PREFIX}*/*/*/{MARKER}"):
        try:
            found = list(root.glob(pat))
        except OSError:
            continue
        for f in found:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not owned_name(f.relative_to(root).parts[0]):
                continue                                   # only in a folder the board's code made
            if isinstance(d, dict) and isinstance(d.get("pid"), int):
                d["folder"] = str(f.parent)
                out[d["pid"]] = d
    return out


def _cmdlines() -> dict[int, str]:
    """pid -> command line of every process running a server.py (other than this one)."""
    out: dict[int, str] = {}
    try:
        if sys.platform == "win32":
            ps = ("Get-CimInstance Win32_Process -Filter \"CommandLine like '%server.py%'\" | "
                  "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                               text=True, timeout=60, creationflags=config.NO_WINDOW)
            rows = json.loads(r.stdout or "[]") if r.returncode == 0 and (r.stdout or "").strip() else []
            for row in rows if isinstance(rows, list) else [rows]:
                if isinstance(row, dict) and isinstance(row.get("ProcessId"), int):
                    out[row["ProcessId"]] = str(row.get("CommandLine") or "")
        elif sys.platform.startswith("linux"):
            for d in pathlib.Path("/proc").iterdir():
                if d.name.isdigit():
                    try:
                        out[int(d.name)] = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
                    except OSError:
                        continue
        else:
            r = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True, timeout=60)
            for line in (r.stdout or "").splitlines():
                pid, _, args = line.strip().partition(" ")
                if pid.isdigit():
                    out[int(pid)] = args
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return {pid: c for pid, c in out.items() if "server.py" in c and pid != os.getpid()}


def _script_of(cmd: str) -> pathlib.Path | None:
    for w in cmd.replace('"', " ").split():
        if w.lower().endswith("server.py"):
            return _real(pathlib.Path(w))
    return None


def _has_git_entry(folder: pathlib.Path) -> bool:
    """True when folder/.git exists (directory, worktree file, or link), or probing it fails safely."""
    try:
        (folder / ".git").lstat()
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def _is_standalone_checkout(script_dir: pathlib.Path, ancestor_cwd: pathlib.Path,
                            root: pathlib.Path | None = None) -> bool:
    """True when script_dir is a standalone repository or Board environment strictly under ancestor_cwd."""
    cur = script_dir
    while cur != ancestor_cwd and _inside(cur, ancestor_cwd):
        if _has_git_entry(cur):
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return _is_board_environment(script_dir, root=root)


def _is_board_environment(folder: pathlib.Path, root: pathlib.Path | None = None) -> bool:
    """True when the folder is a configured Board installation (its .env, or its data lock outside the temp folder):
    such a board, Staging's for one, is never a thread's test board, also when a thread works in that very folder."""
    try:
        if (folder / ".env").is_file():
            return True
    except OSError:
        return True
    temp = _real(root or temp_root())
    if not _inside(folder, temp):
        try:
            if (folder / "data" / "board.lock").is_file() or (appdata.checkout_data(folder) / "board.lock").is_file():
                return True
        except OSError:
            return True
    return False


def owner(pid: int, cmd: str, marker: dict[str, Any] | None, state: dict[str, Any],
          root: pathlib.Path | None = None) -> str | None:
    """The thread that started this test board, or None when nothing tells."""
    if marker and marker.get("thread"):
        return str(marker["thread"])
    tid = peers.marked(pid)
    if tid and tid != peers.UNKNOWN:
        return tid
    roots = peers.run_roots(state, dict(store.procs))
    for p in peers.ancestry(pid) or []:
        if p in roots:
            return roots[p]
    script = _script_of(cmd)
    if script and not _inside(script, _real(config.HERE)):
        best = ("", 0)
        for t_id, t in (state.get("threads") or {}).items():
            cwd = str(t.get("cwd") or "")
            if not cwd or t.get("cloud"):
                continue                                   # a cloud thread runs in the cloud: no process here is its own
            real_cwd = _real(pathlib.Path(cwd))
            if not _inside(script.parent, real_cwd):
                continue
            if (_is_standalone_checkout(script.parent, real_cwd, root=root) if real_cwd != script.parent
                    else _is_board_environment(script.parent, root=root)):
                continue
            if len(cwd) > best[1]:
                best = (t_id, len(cwd))
        if best[0]:
            return best[0]
    return None


_WIN = sys.platform == "win32"       # (a name of its own: a test takes the Windows way without changing sys.platform)


def _stop(pid: int, started: int | None = None) -> bool:
    """Stops the test board; True when it is gone. What counts is whether the process is gone, not what the stop
    command says: on Windows, when python starts through a launcher (uv, the py launcher), taskkill /T kills the
    server first, the launcher then ends by itself, and taskkill reports "no running instance" (255) for a board
    that is gone. Elsewhere the board may end between the check and the signal (ProcessLookupError)."""
    if not _alive(pid):
        return True                                       # gone already (a launcher's stop took its child along)
    if started is not None and peers.started(pid) != started:
        return False                                      # the number went to another process meanwhile: not stopped
    try:
        if _WIN:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=60,
                           creationflags=config.NO_WINDOW)
        else:
            os.kill(pid, 15)
            if _gone_within(pid, 3.0):
                return True
            os.kill(pid, 9)
    except (OSError, subprocess.SubprocessError):
        pass
    return _gone_within(pid, 5.0)


def _children(pid: int, cmds: dict[int, str], folder: str = "", marked: Any = (),
              root: pathlib.Path | None = None) -> list[int]:
    """server.py processes that belong to a board whose own process may be only a launcher (venv python, uv, the py
    launcher): when the launcher has ended, its server.py child lives on under another number. Those are the ones
    running the same script as the board's command line, or a script inside the board's own folder. Never this board
    (or what holds the live data), never a test board that has a marker of its own (it is judged on its own)."""
    mine = _script_of(cmds.get(pid, ""))
    base = _real(pathlib.Path(folder)) if folder else None
    guard = [_real(config.HERE), *protected()]
    temp = _real(root or temp_root())
    out = []
    for q, c in cmds.items():
        if q == pid or q == os.getpid() or q in marked:
            continue
        script = _script_of(c)
        if script is None or any(_inside(script, g) or script == g for g in guard):
            continue
        if base is not None and _inside(script, base):
            out.append(q)
            continue
        if mine is not None and script == mine:
            if not _inside(script.parent, temp) and (_lock_held(script.parent / "data") or _lock_held(appdata.checkout_data(script.parent))) and pid not in (peers.ancestry(q) or []):
                continue
            out.append(q)
    return out


def _gone_within(pid: int, secs: float) -> bool:
    end = time.monotonic() + secs
    while True:
        if not _alive(pid):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)


# Windows lets go of a dead process's file locks some time after the process has ended ("the time it takes ... depends
# on available system resources", LockFileEx): a board reported gone can hold its data folder's lock a little longer.
LOCK_RELEASE_S = 10.0


def _released(folder: pathlib.Path, secs: float) -> bool:
    """The stopped board's data-folder lock is let go within secs: only then is its folder no longer in use."""
    end = time.monotonic() + secs
    while _lock_held(folder):
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)
    return True


def _alive(pid: int) -> bool:
    from . import runs
    try:
        return bool(runs.pid_alive(pid))
    except Exception:
        return False


def test_boards(state: dict[str, Any], root: pathlib.Path) -> list[dict[str, Any]]:
    """Every running test board: {"pid", "port", "thread", "folder", "stop": why or ""}."""
    marks = _markers(root)
    cmds = _cmdlines()
    found: list[dict[str, Any]] = []
    threads_ = state.get("threads") or {}
    for pid in sorted(set(marks) | set(cmds)):
        if pid == os.getpid():
            continue
        mk = marks.get(pid)
        if mk and pid not in cmds and not _alive(pid):
            # its launcher ended but the server it started runs on (#456): only a server.py that runs a script of this
            # board's own folder (or the board's script), while a board holds that folder's lock, is that server
            if not _lock_held(pathlib.Path(str(mk.get("folder") or ""))):
                continue                                       # that board ended; its folder goes with the folders
            kids = [q for q in _children(pid, cmds, mk["folder"], marks, root=root) if peers.started(q) is not None]
            if not kids:
                continue
            tid = owner(kids[0], cmds.get(kids[0], ""), mk, state, root=root)
            if tid is not None:
                found.append({"pid": kids[0], "pids": kids, "started": {q: peers.started(q) for q in kids},
                              "port": mk.get("port"), "thread": tid, "folder": mk["folder"], "stop": _why(threads_.get(tid))})
            continue
        if pid not in cmds:
            continue                                           # no server.py runs under that number (or can't tell)
        now_started = peers.started(pid)
        if now_started is None:
            continue                                           # which process holds the number can't be told: left
        if mk:
            # a marker is only believed for the process that wrote it: the same start time, and a board holding the
            # lock of that data folder (a marker anyone wrote for another process's number names neither)
            if mk.get("started") != now_started or not _lock_held(pathlib.Path(str(mk.get("folder") or ""))):
                mk = None
            elif mk.get("data") and _real(pathlib.Path(str(mk["data"]))) in protected():
                continue
        tid = owner(pid, cmds.get(pid, ""), mk, state, root=root)
        if tid is None:
            continue                                           # nobody can be said to have started it: left alone
        pids = [pid, *[q for q in _children(pid, cmds, (mk or {}).get("folder", ""), marks, root=root) if peers.started(q) is not None]]
        found.append({"pid": pid, "pids": pids, "started": {q: (now_started if q == pid else peers.started(q)) for q in pids},
                      "port": (mk or {}).get("port"), "thread": tid, "folder": (mk or {}).get("folder", ""),
                      "stop": _why(threads_.get(tid))})
    return found


def _why(t: dict[str, Any] | None) -> str:
    if t is None:
        return "its thread is no longer on the board"
    return "its thread is done" if t.get("status") == "done" and t.get("run") != "running" else ""


# ---- test folders ----------------------------------------------------------------------------------------------------

def _scan(folder: pathlib.Path) -> tuple[float, int]:
    """The newest modification time in the folder (itself included) and the bytes its files hold. Links are not followed."""
    newest, size = 0.0, 0
    try:
        newest = folder.lstat().st_mtime
    except OSError:
        return time.time(), 0
    try:
        for dirpath, dirnames, filenames in os.walk(folder, followlinks=False, onerror=lambda e: None):
            for name in filenames + dirnames:
                try:
                    st = os.lstat(os.path.join(dirpath, name))
                except OSError:
                    continue
                newest = max(newest, st.st_mtime)
                if name in filenames:
                    size += st.st_size
    except OSError:
        return time.time(), 0
    return newest, size


def in_use(state: dict[str, Any]) -> str:
    """The records of every thread that is not done, as one text: a folder named in it is in use."""
    from . import runs
    return "\n".join(json.dumps(t, ensure_ascii=False) for tid, t in (state.get("threads") or {}).items()
                     if t.get("status") != "done" or t.get("run") == "running" or tid in store.procs or tid in runs._starting)


def candidates(root: pathlib.Path, state: dict[str, Any], now: float, kept_by_boards: set[str]) -> list[tuple[pathlib.Path, int]]:
    """board-* folders in the temp folder that may go: (folder, bytes)."""
    out: list[tuple[pathlib.Path, int]] = []
    used = in_use(state).casefold()
    guard = protected()
    real_root = _real(root)
    try:
        entries = list(os.scandir(root))
    except OSError:
        return out
    for e in entries:
        if not owned_name(e.name):
            continue                                       # not a folder the board's code made: never touched
        p = pathlib.Path(e.path)
        try:
            if not e.is_dir(follow_symlinks=False) or _is_link(p):
                continue
            rp = _real(p)
            if rp.parent != real_root or any(rp == g or _inside(g, rp) or _inside(rp, g) for g in guard):
                continue                                   # never the live data, the board itself, or what holds them
            if e.name.casefold() in used or _lock_held(p) or str(p) in kept_by_boards or any(_inside(pathlib.Path(k), p) for k in kept_by_boards):
                continue
            newest, size = _scan(p)
        except OSError:
            continue
        if now - newest < OLDER_THAN_S:
            continue
        out.append((p, size))
    return out


def _busy(p: pathlib.Path) -> bool:
    return p.name.casefold() in in_use(store.state).casefold() or _is_link(p) or _lock_held(p)


def _is_git_file(p: pathlib.Path) -> bool:
    """True when p/.git is a regular file (git worktree pointer), or when probing it fails safely."""
    try:
        return (p / ".git").is_file()
    except OSError:
        return True                                       # can't tell: leave it


def _remove(p: pathlib.Path, size: int) -> int:
    """Removes the folder; the bytes it freed (all, or what went before a locked file stopped it)."""
    if _is_git_file(p):
        # Only git may remove a clean, unlocked checkout of this repository.
        # Release store.lock before subprocess or filesystem lock I/O.
        try:
            cmd = ["git", "-C", str(config.HERE), *config.GIT_SAFE, "worktree"]
            listing = subprocess.run([*cmd, "list", "--porcelain", "-z"], capture_output=True, timeout=15, check=True)
            record = b"worktree " + os.fsencode(p.resolve().as_posix()) + b"\0"
            if not any(row.startswith(record) and b"\0branch refs/heads/" in row and b"\0locked" not in row
                       for row in listing.stdout.split(b"\0\0")):
                return 0
            status = subprocess.run(["git", "-C", str(p), *config.GIT_SAFE, "status", "--porcelain", "--ignored"],
                                    capture_output=True, timeout=15, check=True)
            if status.stdout:
                return 0
            if _is_link(p) or _lock_held(p):
                return 0
            with store.lock:
                if p.name.casefold() in in_use(store.state).casefold():
                    return 0
            subprocess.run([*cmd, "remove", str(p)], capture_output=True, timeout=10, check=True)
        except (OSError, subprocess.SubprocessError):
            return 0
    else:
        if _is_link(p) or _lock_held(p) or _is_git_file(p):
            return 0
        # A thread can start during the scan. Claim by rename under lock, then
        # delete outside the lock. Keep an owned name so interrupted removals retry.
        with store.lock:
            if p.name.casefold() in in_use(store.state).casefold() or _is_git_file(p):
                return 0
            claimed = p.with_name(p.name[:-8] + os.urandom(4).hex())
            try:
                if claimed.exists() or claimed.is_symlink():
                    return 0
                p.rename(claimed)
            except OSError:
                return 0
        p = claimed
        try:
            rmtree(p)
        except OSError:
            pass
    try:
        if not p.exists():
            return size
    except OSError:
        return 0
    return max(0, size - _scan(p)[1])


def _writable_again(func: Any, path: str, _exc: Any) -> None:
    """A read-only file (git marks its objects so; Windows then refuses to delete them) is made writable and removed;
    anything else that can't go is left. shutil also reports failed opens, scans and stats here (their callables take
    more than a path), so only removals are retried; an unreadable folder is made accessible and left for the caller."""
    try:
        os.chmod(path, 0o700)
        if func in (os.unlink, os.remove, os.rmdir):
            func(path)
    except OSError:
        pass


def rmtree(p: pathlib.Path) -> None:
    """shutil.rmtree that also removes read-only files (Windows). Links inside are removed, never followed."""
    shutil.rmtree(p, onerror=_writable_again)          # (onexc from Python 3.12; the board runs on 3.11)


# ---- the round -------------------------------------------------------------------------------------------------------

def run_once(
    now: float | None = None,
    root: pathlib.Path | None = None,
    *,
    include_storage: bool | None = None,
    pressure: str | None = None,
    policy_override: Any = None,
) -> dict[str, Any] | None:
    """One cleanup round. Returns the logged entry, or None when nothing was there to clean."""
    if not _lock.acquire(blocking=False):
        return None
    try:
        now = time.time() if now is None else now
        explicit_root = root is not None
        root = root or temp_root()
        with store.lock:
            state = json.loads(json.dumps({"threads": store.state.get("threads") or {}}))
        from . import local_worktree, scratch
        for tid in state["threads"]:
            local_worktree.cleanup(tid)
            scratch.cleanup(tid)
        boards = test_boards(state, root)
        stopped, still = [], set()
        for b in boards:
            if not b["stop"]:
                continue
            with store.lock:
                if b["thread"] in store.procs or not _why(store.state["threads"].get(b["thread"])):
                    if b["folder"]:
                        still.add(b["folder"])
                    continue
            gone = [_stop(q, b["started"].get(q)) for q in b["pids"]]   # the board and any server its launcher started
            if all(gone) and b["folder"] and not _released(pathlib.Path(b["folder"]), LOCK_RELEASE_S):
                still.add(b["folder"])                         # stopped, but its folder still reads as in use: kept
            if all(gone):
                stopped.append({k: b[k] for k in ("pid", "port", "thread", "stop")})
            elif b["folder"]:
                still.add(b["folder"])                         # something of it still runs: its folder stays
        kept = {b["folder"] for b in boards if b["folder"] and not b["stop"]} | still
        removed, freed = [], 0
        for p, size in candidates(root, state, now, kept):
            try:
                got = _remove(p, size)
                missing = not p.exists()
            except OSError:
                continue
            if got or missing:
                removed.append(p.name)
                freed += got
        storage_summary: dict[str, Any] = {}
        eff_pressure = pressure or ""
        run_storage = (not explicit_root and not is_test_data()) if include_storage is None else include_storage
        if run_storage:
            from . import storage
            pol = storage.storage_policy(policy_override)
            if pol["enabled"]:
                storage_cats: tuple[str, ...] = ("worktrees", "artifacts", "tool_caches")
                if pol.get("agy_cli_cleanup"):
                    storage_cats = (*storage_cats, "agy_cli_history")
                rep = storage.prune(
                    dry_run=False,
                    now=now,
                    state=state,
                    temp_root=root,
                    categories=storage_cats,
                    pressure_override=pressure,
                    policy_override=policy_override,
                    kept_by_boards=kept,
                    log_result=False,
                    acquire_lock=False,
                )
                eff_pressure = str(rep.get("pressure", {}).get("effectiveLevel") or eff_pressure)
                for item in rep.get("removed") or []:
                    removed.append(str(item.get("name") or item.get("path") or ""))
                freed += int(rep.get("freedBytes") or 0)
                by_cat = rep.get("byCategory") or {}
                storage_summary = {k: v for k, v in by_cat.items() if isinstance(v, dict) and int(v.get("count") or 0) > 0}
        if not stopped and not removed:
            return None
        entry: dict[str, Any] = {"at": store.now(), "folders": len(removed), "bytes": freed, "boards": len(stopped),
                                 "stopped": stopped, "names": removed[:20]}
        if storage_summary:
            entry["storage"] = storage_summary
        if eff_pressure:
            entry["pressure"] = eff_pressure
        line = (f"cleanup: removed {len(removed)} item(s) in {root}, {human(freed)} freed; "
                f"stopped {len(stopped)} test board(s)"
                + (": " + ", ".join(f"pid {s['pid']} (thread {s['thread']}, {s['stop']})" for s in stopped) if stopped else ""))
        print(line, flush=True)
        try:
            with open(LOG, "a", encoding="utf-8", errors="backslashreplace") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass
        return entry
    finally:
        _lock.release()


def disk_pressure_tick(now: float | None = None) -> dict[str, Any]:
    """Periodic low-disk pressure check registered on orch.WATCHES (delegates to board.storage)."""
    from . import storage
    return storage.pressure_watch_tick(now=now)


def loop() -> None:
    """The board's own thread for this: a round can take minutes on a full temp folder."""
    from . import stray_servers
    stray_servers.scan()
    time.sleep(FIRST_AFTER_S)
    while True:
        try:
            run_once(include_storage=True)
            from . import cloudturns
            cloudturns.compact()
        except Exception as e:                            # never takes the board down
            print("cleanup:", type(e).__name__, e, flush=True)
        time.sleep(EVERY_S)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def totals(log: pathlib.Path | None = None) -> dict[str, Any]:
    """Everything the cleanup did, summed over its log: for the stats page."""
    out: dict[str, Any] = {"rounds": 0, "folders": 0, "bytes": 0, "boards": 0, "since": "", "last": ""}
    try:
        lines = (log or LOG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        out["rounds"] += 1
        for k in ("folders", "bytes", "boards"):
            out[k] += int(e.get(k) or 0)
        out["since"] = out["since"] or str(e.get("at") or "")
        out["last"] = str(e.get("at") or out["last"])
    out["freed"] = human(out["bytes"])
    return out
