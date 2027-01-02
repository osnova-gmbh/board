"""The board's housekeeping behind one interface: a registry of its jobs, what each may touch, its schedule, its last
run and result, and one decision-log line per action (data/housekeeping.jsonl; inside the board also the board's own
decision log).

Jobs: the disk cleanup (board/cleanup.py, its own hourly loop), the memory jobs (board/memjobs.py), the folder jobs
(board/diskjobs.py: old work copies, .scratch and data backups of the board's own folders) and a read-only list of the
scheduled tasks the board knows of. The memory and folder jobs are off until board-settings.json switches them on:

    "housekeeping": {"jobs": {"docker-vm-cache": true, "docker-leftovers": true, "orphan-processes": true,
                              "finished-tests": true, "kernel-memory": true, "old-work-copies": true,
                              "old-scratch": true, "old-backups": true},
                     "worktreeDays": 3, "scratchDays": 7, "backupDays": 14, "backupsKeep": 3,
                     "protect": ["<more names never to touch>"]}

When on, the board runs each on its schedule (loop). What a folder job leaves because it holds unsaved work is listed
once in the log and on the read-only route. A test board never runs them. Every job also runs by hand:
`python -I scripts/housekeeping.py list | run <job> | dry-run <job>`; a dry run lists what the job would do and changes
nothing (it writes no log line either). The read-only route GET /api/housekeeping serves view().

The rules are the owner's (from the disk cleanup): only what a finished owner started, proven by owner and age; never a
live session's containers or processes; never the customer invoice processor or its scheduled tasks (memjobs.PROTECTED);
.wslconfig and the PC's other settings are the owner's: a job may write a recommendation, never the change."""
from __future__ import annotations

import argparse
import functools
import json
import os
import pathlib
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import diskjobs, memjobs
from .core import config
from .db import SqliteBoardStore

LOG_NAME = "housekeeping.jsonl"
CHECK_EVERY_S = 60
FIRST_AFTER_S = 600
LOG_READ_MAX = 2 * 1024 * 1024
_running = threading.Lock()


def log_file() -> pathlib.Path:
    return config.DATA / LOG_NAME


@dataclass(frozen=True)
class Job:
    name: str
    title: str
    touches: str
    never: str
    every_s: int | None            # None: not on a schedule of the housekeeping's own
    schedule: str
    kind: str                      # "memory", "files" (the board's own folders), "disk" or "list"


JOBS: tuple[Job, ...] = (
    Job("disk-cleanup", "Disk cleanup",
        "board-* test folders in the temp folder the board's code made (older than a day), test boards of done threads, "
        "the board's own worktrees, artifacts and tool caches under disk pressure",
        "the live data folder, the board's own folder, a folder a thread that is not done names, links", None,
        "every hour, inside the board (board/cleanup.py)", "disk"),
    Job("docker-vm-cache", "Docker VM page cache",
        "the page cache inside Docker's WSL VM (drop_caches in docker-desktop)",
        "containers (never stopped), .wslconfig and other PC settings (a recommendation only)", 1800,
        "every 30 min when switched on", "memory"),
    Job("docker-leftovers", "Docker leftovers",
        "exited containers of finished owners (10 min after they ended), dangling images older than an hour, "
        "build cache unused for a day, anonymous volumes no container uses (older than 10 min)",
        "running containers, named volumes, anything of an unknown or unfinished owner (listed), protected systems", 3600,
        "every hour when switched on", "memory"),
    Job("orphan-processes", "Orphan agent processes",
        "python, node, claude, codex, pi and antigravity processes this board started for a done or removed thread, "
        "whose parent is gone, older than 30 min",
        "live runs and what they started, this board, the Claude app, interactive Claude sessions, anything the board's "
        "marks don't name, protected systems", 900, "every 15 min when switched on", "memory"),
    Job("finished-tests", "Finished tests",
        "pytest and Playwright processes and automation browsers whose test run ended (parent gone, 10 min), test "
        "boards of done threads",
        "tests still running, a pytest nothing ties to a finished thread (listed), protected systems", 900,
        "every 15 min when switched on", "memory"),
    Job("kernel-memory", "Kernel memory watch",
        "nothing: reads the non-paged pool and writes one line and one note a day above 4 GB",
        "everything (report only)", 3600, "every hour when switched on", "memory"),
    Job("old-work-copies", "Old work copies",
        "work copies under the board's own .worktrees folder that belong to no open thread, are older than worktreeDays "
        "(3), have no uncommitted change and no commit missing from the remote: git worktree remove, the branch stays",
        "a work copy of an open thread, one with unsaved work or a lock (listed once), anything outside the board's "
        "folder, links, protected systems", 21600, "every 6 hours when switched on", "files"),
    Job("old-scratch", "Old scratch",
        "entries of the board's own .scratch folder whose newest file is older than scratchDays (7)",
        "an entry an open thread works in, one holding a git checkout with unsaved work (listed once), anything "
        "outside the board's folder, links, protected systems", 21600, "every 6 hours when switched on", "files"),
    Job("old-backups", "Old data backups",
        "the board's data backups (backups folder, board.db.*.bak) older than backupDays (14), except the newest "
        "backupsKeep (3)",
        "the three newest backups, the live database and state, anything outside the data folder, links, protected "
        "systems", 21600, "every 6 hours when switched on", "files"),
    Job("scheduled-tasks", "Scheduled tasks",
        "nothing: lists the board's own schedules and the PC's scheduled tasks the board knows of",
        "every scheduled task (never changed, run or enabled)", None, "on demand", "list"),
)
BY_NAME = {j.name: j for j in JOBS}


# ---- settings ---------------------------------------------------------------------------------------------------------

def settings() -> dict[str, Any]:
    raw = config.setting("housekeeping", {})
    return dict(raw) if isinstance(raw, dict) else {}


def switched_on(name: str, cfg: dict[str, Any] | None = None) -> bool:
    """A memory job runs on its schedule only when board-settings.json switches it on (BOARD_HOUSEKEEPING=0: none)."""
    if os.environ.get("BOARD_HOUSEKEEPING") == "0" or BY_NAME[name].kind not in ("memory", "files"):
        return False
    jobs = (cfg if cfg is not None else settings()).get("jobs")
    return isinstance(jobs, dict) and jobs.get(name) is True


# ---- the board's threads, read without changing anything ----------------------------------------------------------

def read_threads(data: pathlib.Path) -> dict[str, dict[str, Any]] | None:
    """The threads of the board whose data folder this is, read only (board.db opened read-only, else state.json);
    None when neither can be read (then no owner counts as proven)."""
    db = data / "board.db"
    if db.is_file():
        rows = SqliteBoardStore.read_thread_bodies_readonly(db)
        if rows is not None:
            try:
                return {code: json.loads(body) for code, body in rows}
            except ValueError:
                pass
    try:
        got = json.loads((data / "state.json").read_text(encoding="utf-8"))
        threads = got.get("threads") if isinstance(got, dict) else None
        return threads if isinstance(threads, dict) else None
    except (OSError, ValueError):
        return None


def _in_board() -> bool:
    """This process is a board (its state is loaded), not the command line next to one."""
    store = sys.modules.get("board.store")       # vars, not getattr: reading an attribute would load the state
    return store is not None and "state" in vars(store) and "board.app" in sys.modules


def context(host: memjobs.Host | None = None, data: pathlib.Path | None = None,
            threads: dict[str, dict[str, Any]] | None = None, log: bool = True) -> memjobs.Ctx:
    """What the jobs know: inside the board its live state and runs; on the command line the threads read from the
    data folder. Live runs: every thread whose run is going and the process it runs in."""
    data = data or config.DATA
    busy: set[str] = set()
    inside = _in_board() and data == config.DATA and threads is None
    if inside:
        from . import store
        with store.lock:
            threads = json.loads(json.dumps(store.state.get("threads") or {}))
            busy = set(store.procs)
            pids = {tid: getattr(p, "pid", None) for tid, p in store.procs.items()}
    else:
        threads = threads if threads is not None else read_threads(data)
        pids = {}
    live: dict[int, str] = {pid: tid for tid, pid in pids.items() if isinstance(pid, int) and pid > 0}
    for tid, t in (threads or {}).items():
        if t.get("run") == "running" and isinstance(t.get("pid"), int) and t["pid"] > 0:
            live[t["pid"]] = tid
            busy.add(tid)
    return memjobs.Ctx(host=host or memjobs.Host(), threads=threads, data=data, live_runs=live, busy=busy,
                       settings=settings(), in_board=inside, log=(lambda e: record(e, data)) if log else None)


# ---- the log --------------------------------------------------------------------------------------------------------

def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def record(entry: dict[str, Any], data: pathlib.Path | None = None) -> None:
    """One line in data/housekeeping.jsonl; inside the board the same in the board's decision log."""
    entry = {"at": _now(), **entry}
    try:
        with open((data or config.DATA) / LOG_NAME, "a", encoding="utf-8", errors="backslashreplace") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass
    if _in_board() and (data is None or data == config.DATA):
        from . import store
        a = entry.get("action") or {}
        what = (f"{a.get('do')} {a.get('target')} ({'done' if a.get('ok') else 'failed'}): {a.get('why') or a.get('detail') or ''}"
                if a else (f"left {entry['listed'].get('target')}: {entry['listed'].get('why')}" if isinstance(entry.get("listed"), dict)
                           else str(entry.get("summary") or "")))
        try:
            store.log_decision({"thread": "BOARD", "decision": "housekeeping", "source": "board",
                                "message": f"{entry.get('job')}: {what}"[:500]})
        except Exception as e:                            # the line in housekeeping.jsonl stands; the board goes on
            print("housekeeping: decision log:", type(e).__name__, e, flush=True)


def read_log(data: pathlib.Path | None = None, limit: int = 2000) -> list[dict[str, Any]]:
    f = (data or config.DATA) / LOG_NAME
    try:
        with open(f, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - LOG_READ_MAX))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines()[-limit:]:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def _disk_last(data: pathlib.Path) -> dict[str, Any] | None:
    try:
        lines = (data / "cleanup.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            return {"at": e.get("at"), "result": f"removed {e.get('folders', 0)} folder(s), "
                                                  f"{int(e.get('bytes') or 0) / memjobs.MB:.0f} MB freed, "
                                                  f"stopped {e.get('boards', 0)} test board(s)"}
    return None


def last_runs(data: pathlib.Path | None = None) -> dict[str, dict[str, Any]]:
    data = data or config.DATA
    out: dict[str, dict[str, Any]] = {}
    for e in read_log(data):
        if e.get("run") and e.get("job") in BY_NAME:
            out[str(e["job"])] = {"at": e.get("at"), "result": e.get("summary"), "error": e.get("error") or ""}
    disk = _disk_last(data)
    if disk:
        out["disk-cleanup"] = disk
    return out


# ---- running a job ----------------------------------------------------------------------------------------------------

def summary(res: dict[str, Any]) -> str:
    acts = res.get("actions") or []
    done = [a for a in acts if a.get("ok")]
    verb = "would do" if res.get("dry") else "did"
    parts = [f"{verb} {len(acts) if res.get('dry') else len(done)} action(s)"]
    if not res.get("dry") and len(done) < len(acts):
        parts.append(f"{len(acts) - len(done)} failed")
    if res.get("left"):
        parts.append(f"left {len(res['left'])}")
    if res.get("dry"):
        freed = sum(int(a.get("bytes") or 0) for a in acts)
    else:
        freed = int(res.get("freedBytes") or 0)
    if freed:
        parts.append(f"{'about ' if res.get('dry') else ''}{int(freed) / memjobs.GB:.2f} GB {'held' if res.get('dry') else 'freed'}")
    if res.get("error"):
        parts.append("error: " + str(res["error"]))
    return ", ".join(parts)


def _noted_today(data: pathlib.Path) -> bool:
    today = time.strftime("%Y-%m-%d")
    return any(e.get("job") == "kernel-memory" and e.get("action") and str(e.get("at", "")).startswith(today)
               for e in read_log(data))


def run(name: str, dry: bool, ctx: memjobs.Ctx | None = None) -> dict[str, Any]:
    """Runs one job (dry: only lists what it would do, and logs nothing). The result: actions, what was left and why,
    notes, the error if any; a real run also writes its summary line."""
    if name not in BY_NAME:
        raise KeyError(name)
    job = BY_NAME[name]
    if job.kind == "list":
        return scheduled_tasks(ctx.host if ctx else memjobs.Host())
    if job.kind == "disk":
        return _disk(dry)
    ctx = ctx or context(log=not dry)
    if dry:
        ctx.log = None
    fn: Callable[..., dict[str, Any]] = memjobs.JOBS.get(name) or diskjobs.JOBS[name]
    if name == "kernel-memory":
        fn = functools.partial(fn, already_today=_noted_today(ctx.data))
    try:
        res = fn(ctx, dry)
    except Exception as e:                                 # a broken job never takes the board down
        res = {**memjobs.result(name, dry), "error": f"{type(e).__name__}: {e}"}
    res["summary"] = summary(res)
    if not dry:
        entry = {"job": name, "run": True, "summary": res["summary"], "error": res.get("error") or "",
                 "left": len(res.get("left") or [])}
        if res.get("measured"):
            entry["measured"] = res["measured"]
        record(entry, ctx.data)
        if name == "kernel-memory" and res.get("notes") and any(a.get("ok") for a in res.get("actions") or []):
            record({"job": name, "note": res["notes"][0]}, ctx.data)       # the owner's note: once a day
        if job.kind == "files":
            _list_left_once(name, res, ctx.data)
        if res.get("actions") or res.get("error"):
            print(f"housekeeping: {name}: {res['summary']}", flush=True)
    return res


def _list_left_once(name: str, res: dict[str, Any], data: pathlib.Path) -> None:
    """What a folder job left (unsaved work, an open thread's folder) gets one log line the first time, not every run."""
    seen = {(e.get("job"), e["listed"].get("target"), e["listed"].get("why"))
            for e in read_log(data) if isinstance(e.get("listed"), dict)}
    for item in res.get("left") or []:
        key = (name, item.get("target"), item.get("why"))
        if key not in seen:
            seen.add(key)
            record({"job": name, "listed": {k: item.get(k) for k in ("do", "target", "owner", "why")}}, data)


def _board_holds(data: pathlib.Path) -> bool:
    """A board runs on this data folder: its board.lock is locked (as board/cleanup.py tells). Can't tell: held."""
    lock = data / "board.lock"
    if not lock.is_file():
        return False
    try:
        f = open(lock, "r+", encoding="utf-8")
    except OSError:
        return True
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
        return False
    except OSError:
        return True
    finally:
        f.close()


def _disk(dry: bool) -> dict[str, Any]:
    """The disk cleanup: it reads the board's own state, so it runs inside the board (or by hand while no board runs
    on this data folder: then loading the state is what a start would do)."""
    res = memjobs.result("disk-cleanup", dry)
    if not _in_board() and _board_holds(config.DATA):
        res["notes"].append("a board runs on this data folder: its disk cleanup runs inside it every hour; last result: "
                            + str((_disk_last(config.DATA) or {}).get("result") or "none logged"))
        res["summary"] = summary(res)
        return res
    from . import cleanup, store
    if dry:
        with store.lock:
            state = json.loads(json.dumps({"threads": store.state.get("threads") or {}}))
        root = cleanup.temp_root()
        boards = cleanup.test_boards(state, root)
        kept = {b["folder"] for b in boards if b["folder"] and not b["stop"]}
        for b in boards:
            (res["actions"].append({"do": "stop test board", "target": b["pid"], "owner": b["thread"], "why": b["stop"], "would": True})
             if b["stop"] else memjobs.leave(res, {"do": "stop test board", "target": b["pid"], "owner": b["thread"]}, "its thread is not done"))
        for p, size in cleanup.candidates(root, state, time.time(), kept):
            res["actions"].append({"do": "remove test folder", "target": p.name, "bytes": size, "would": True})
    else:
        entry = cleanup.run_once(include_storage=True)
        if entry:
            res["actions"].append({"do": "cleanup round", "ok": True, "freedBytes": int(entry.get("bytes") or 0),
                                   "target": f"{entry.get('folders', 0)} folder(s), {entry.get('boards', 0)} test board(s)"})
            res["freedBytes"] = int(entry.get("bytes") or 0)
    res["summary"] = summary(res)
    return res


# ---- scheduled tasks (read only) ---------------------------------------------------------------------------------------

KNOWN_TASKS = re.compile(r"(?i)board|claude|codex|docker|wsl|" + "|".join(re.escape(p) for p in ("cogit", "lexware", "invoice")))

_TASKS = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
          "@(Get-ScheduledTask -ErrorAction SilentlyContinue | Select-Object TaskName,TaskPath,"
          "@{n='State';e={[string]$_.State}}) | ConvertTo-Json -Compress")


def scheduled_tasks(host: memjobs.Host) -> dict[str, Any]:
    """The board's own schedules and the PC's scheduled tasks whose name says they are the board's, an agent's,
    Docker's or WSL's, or a protected system's. Read only: none is ever changed, run or enabled here."""
    res = memjobs.result("scheduled-tasks", True)
    res["dry"] = False
    res["board"] = [{"name": j.name, "schedule": j.schedule, "on": j.kind == "disk" or switched_on(j.name)}
                    for j in JOBS if j.kind != "list"]
    protect = memjobs.Ctx(host=host, threads=None, settings=settings()).protect()
    tasks: list[dict[str, Any]] = []
    if host.windows:
        code, out = host.powershell(_TASKS, 120)
        for r in memjobs._json_any(out) if code == 0 else []:
            name = str(r.get("TaskName") or "")
            path = str(r.get("TaskPath") or "")
            full = path + name
            if not KNOWN_TASKS.search(full):
                continue
            low = full.casefold()
            guard = next((p for p in protect if p in low), "")
            tasks.append({"name": full, "state": str(r.get("State") or ""),
                          **({"protected": f"never touched or enabled ({guard})"} if guard else {})})
        if code != 0:
            res["error"] = "couldn't list the scheduled tasks"
    else:
        res["notes"].append("not a Windows PC: the board's own schedules only")
    res["tasks"] = tasks
    res["summary"] = f"{len(res['board'])} board schedule(s), {len(tasks)} known scheduled task(s), " \
                     f"{sum(1 for t in tasks if t.get('protected'))} protected"
    return res


# ---- the schedule -------------------------------------------------------------------------------------------------

def due(now: float, cfg: dict[str, Any], last: dict[str, float]) -> list[str]:
    return [j.name for j in JOBS if j.every_s and switched_on(j.name, cfg) and now - last.get(j.name, 0.0) >= j.every_s]


def loop() -> None:
    """The board's own thread: switched-on memory jobs on their schedules. Never on a test board."""
    from . import fsguard
    if fsguard.is_test_data():
        return
    time.sleep(FIRST_AFTER_S)
    last: dict[str, float] = {}
    while True:
        try:
            now = time.time()
            for name in due(now, settings(), last):
                last[name] = now
                with _running:
                    run(name, dry=False)
        except Exception as e:                            # never takes the board down
            print("housekeeping:", type(e).__name__, e, flush=True)
        time.sleep(CHECK_EVERY_S)


# ---- what the page or a supervisor reads ------------------------------------------------------------------------------

def view(data: pathlib.Path | None = None) -> dict[str, Any]:
    """The registry with each job's last run, the last actions and notes. Names, counts and reasons only: no command
    lines, no thread text."""
    data = data or config.DATA
    cfg = settings()
    last = last_runs(data)
    entries = read_log(data)
    actions = [{"at": e.get("at"), "job": e.get("job"),
                **{k: v for k, v in (e.get("action") or {}).items() if k in ("do", "target", "name", "owner", "why", "ok", "freedBytes")}}
               for e in entries if e.get("action")][-50:]
    notes = [{"at": e.get("at"), "job": e.get("job"), "note": e.get("note")} for e in entries if e.get("note")][-10:]
    left = [{"at": e.get("at"), "job": e.get("job"), **e["listed"]} for e in entries if isinstance(e.get("listed"), dict)][-50:]
    return {"jobs": [{"name": j.name, "title": j.title, "kind": j.kind, "touches": j.touches, "never": j.never,
                      "schedule": j.schedule, "on": True if j.kind == "disk" else switched_on(j.name, cfg),
                      "readOnly": j.kind == "list" or j.name == "kernel-memory", "lastRun": last.get(j.name)}
                     for j in JOBS],
            "actions": actions, "left": left, "notes": notes, "protected": list(memjobs.Ctx(host=memjobs.Host(), threads=None,
                                                                              settings=cfg).protect())}


# ---- the command line ---------------------------------------------------------------------------------------------

def _print_result(res: dict[str, Any]) -> None:
    print(f"{res['job']} ({'dry run' if res.get('dry') else 'run'}): {res.get('summary') or ''}")
    if res.get("measured"):
        print("  measured: " + ", ".join(f"{k}={_fmt(v)}" for k, v in res["measured"].items()))
    for a in res.get("actions") or []:
        mark = "would" if a.get("would") else ("done" if a.get("ok") else "FAILED")
        print(f"  [{mark}] {a.get('do')} {a.get('target')}" + (f" ({a['name']})" if a.get("name") else "")
              + (f" owner {a['owner']}" if a.get("owner") else "") + (f": {a['why']}" if a.get("why") else "")
              + (f" [{_fmt(a['bytes'])}]" if a.get("bytes") else ""))
    for left in res.get("left") or []:
        print(f"  [left] {left.get('do')} {left.get('target')}" + (f" ({left['name']})" if left.get("name") else "")
              + (f" owner {left['owner']}" if left.get("owner") else "") + f": {left.get('why')}")
    for note in res.get("notes") or []:
        print(f"  note: {note}")
    for b in res.get("board") or []:
        print(f"  board: {b['name']}: {b['schedule']} ({'on' if b['on'] else 'off'})")
    for t in res.get("tasks") or []:
        print(f"  task: {t['name']} [{t['state']}]" + (f" {t['protected']}" if t.get("protected") else ""))


def _fmt(v: Any) -> str:
    if isinstance(v, int) and v >= memjobs.MB:
        return f"{v / memjobs.GB:.2f} GB"
    return str(v)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="housekeeping", description="The board's housekeeping jobs.")
    ap.add_argument("command", choices=("list", "run", "dry-run"))
    ap.add_argument("job", nargs="?")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--owner", default="", help="act only on what this thread left (a bounded trial); the rest is listed")
    a = ap.parse_args(argv)
    if a.command == "list":
        v = view()
        if a.json:
            print(json.dumps(v, indent=2, default=str))
            return 0
        for j in v["jobs"]:
            last = j["lastRun"] or {}
            print(f"{j['name']:<18} {'on ' if j['on'] else 'off'}  {j['schedule']}")
            print(f"{'':<18} may touch: {j['touches']}")
            print(f"{'':<18} last run: {last.get('at') or 'never'}" + (f": {last.get('result')}" if last.get("result") else ""))
        return 0
    if a.job not in BY_NAME:
        ap.error(f"job must be one of: {', '.join(BY_NAME)}")
    dry = a.command == "dry-run"
    ctx = None
    if BY_NAME[a.job].kind in ("memory", "files"):
        ctx = context(log=not dry)
        ctx.only_owner = a.owner.strip()
    res = run(a.job, dry=dry, ctx=ctx)
    if a.json:
        print(json.dumps(res, indent=2, default=str))
    else:
        _print_result(res)
    return 1 if res.get("error") else 0
