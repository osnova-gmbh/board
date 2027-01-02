"""A run the board doesn't know is adopted, not refused (docs/plans/restarts-never-hurt.md, part d).

13 Dec, T461: since a restart, an agent's permission questions were refused with "this question doesn't come from that
thread's running agent". The run went on, but the new board did not hold it as the thread's run: the state had marked
the thread idle (its process id could not be checked, or none was saved because the start was under way when the board
stopped), or it named another run id. Agent runs are processes of their own and must never pay for the board's
bookkeeping. So when a question (or the command hook's peek) names thread T and run R, T's current run is not R, and
the asking process is verifiably T's (it carries this board's mark for T, peers.marked) and alive:
  - T has no other live run (runs.live_run, one run per thread): R becomes T's run. Its own process is the topmost
    process above the asker that carries T's mark; its log is logs/T-R.jsonl (runs._start_run names it so). The thread
    runs again, its message is the one the run was started for (or a new row that says so), the board holds the
    process as it holds a re-attached one, and its log is read from the place saved with the run (runs.read_run).
    Decision "run-adopted";
  - another live run holds T: nothing is adopted, and the question is refused as before (one run per thread: a
    second run does not get its steps through beside the first). Decision "stray-run-question".
A process whose thread can't be said (no mark, another thread's, the system can't tell) is refused as before.

At start (store.py) find_run looks for a thread's run whose process id was never saved: the run's own process is the
one carrying the thread's mark whose parent does not, and its output goes into the thread's log (Linux: /proc)."""
from __future__ import annotations

import os
import pathlib
import re
import sys
import threading
import uuid
from typing import Any

from . import peers
from .core import config

RUN_ID = re.compile(r"^[0-9a-f]{6,32}$")
ADOPTED_TEXT = "(the board found this run going after a restart and took it on as the thread's run)"


def log_of(tid: str, run: str) -> pathlib.Path | None:
    """The log of run `run` of thread tid, when there is one (logs are named by thread and run id)."""
    if not RUN_ID.fullmatch(run or "") or not re.fullmatch(r"^[A-Za-z0-9_]{1,40}$", tid or ""):
        return None
    p = config.LOGS / f"{tid}-{run}.jsonl"
    return p if p.is_file() else None


def asker(handler: Any) -> int | None:
    """The process on the other end of a request to the board (None when the system can't say)."""
    addr = getattr(getattr(handler, "server", None), "server_address", None)
    client = getattr(handler, "client_address", None)
    if not isinstance(addr, tuple) or not isinstance(client, tuple):
        return None
    pid = peers.owner(int(client[1]), int(addr[1]))
    return pid if pid and pid > 0 else None


def root_of(pid: int, tid: str) -> int | None:
    """The run's own process: walking up from pid (pid itself first), the topmost of the processes that carry this
    board's mark for tid, one after the other. Processes below them without a mark (a bridge an engine started with
    an environment of its own) are passed over; another thread's mark, or one whose thread can't be said, ends the
    walk with nothing. None when no process in pid's line carries tid's mark."""
    root = None
    for p in peers.ancestry(pid) or [pid]:
        mark = peers.marked(p)
        if mark == tid:
            root = p
        elif root is not None or mark:
            break
    return root


def take(tid: str, run: str, pid: int | None) -> str:
    """A permission question (or peek) from run `run` of thread tid that is not the thread's current run, asked by
    process pid. The asker counts as tid's only when it is (or descends from) a process carrying this board's mark for
    tid (root_of), and that process lives. Returns "current" (it is the thread's run by now),
    "adopted", "stray" (another run holds the thread: nothing adopted, the caller refuses it), or "" (the asker can't
    be verified)."""
    from . import runs, store                   # (here: both import much of the board)
    if not pid or not tid or tid == peers.UNKNOWN or not RUN_ID.fullmatch(run):
        return ""
    root = root_of(pid, tid)
    if not root or not runs.pid_alive(root):
        return ""
    log = log_of(tid, run)
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t:
            return ""
        if t.get("run") == "running" and str(t.get("runId") or "") == run:
            return "current"                       # adopted a moment ago, by its other question
        busy = tid in runs._starting or runs.live_run(tid)
        why = ("another run of this thread is going" if busy else
               "" if log else "its log is not there, so the board can't follow it")
        if not why:
            m = _message_of(tid)
            t.update(run="running", runId=run, status="working", pid=root, pidStarted=peers.started(root), log=str(log))
            t.pop("cutOff", None)
            t.pop("parked", None)
            store.procs[tid] = type("P", (), {"pid": root})()
            runs.refresh_local_running()
    if why:
        store.log_decision({"thread": tid, "decision": "stray-run-question", "source": "rule", "run": run[:32], "pid": root,
                            "reason": f"a question from run {run[:12]}, verifiably this thread's agent, was refused; "
                                      f"the run was not adopted: {why}"})
        return "stray"
    store.log_decision({"thread": tid, "decision": "run-adopted", "source": "rule", "run": run, "pid": root,
                        "message": m["id"],
                        "reason": "a run the board did not hold asked a question: its process carries this thread's "
                                  "mark and the thread had no other run, so it is the thread's run again"})
    store.save_and_push()
    threading.Thread(target=runs.read_run, args=(tid, m, root, log, True), daemon=True).start()
    return "adopted"


def _message_of(tid: str) -> dict[str, Any]:
    """The message the adopted run works on (call with the lock): the thread's running one, the one the start marked
    as cut off (store.CUT_OFF_ANSWER) when nothing
    came after it, or a new row that says what happened."""
    from . import store
    mine = [m for m in store.state["messages"] if m.get("thread") == tid and m.get("state") != "deleted"]
    m = next((m for m in reversed(mine) if m.get("state") == "running"), None)
    if m is None and mine and mine[-1].get("state") == "stopped" and mine[-1].get("answer") == store.CUT_OFF_ANSWER:
        m = mine[-1]
        store.preserve_finished(m, carry_authority=True)
        for k in ("answer", "answeredAt"):
            m.pop(k, None)
        m["state"] = "running"
    if m is None:
        m = {"id": uuid.uuid4().hex[:10], "thread": tid, "principal": "board", "text": ADOPTED_TEXT, "at": store.now(), "state": "running",
             "startedAt": store.now(), "auto": True, "adopted": True}
        store.state["messages"].append(m)
    m.setdefault("live", "")
    return m


def _linux_fd1(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/fd/1")
    except OSError:
        return ""


def run_roots(skip: set[int] | frozenset[int] = frozenset()) -> list[tuple[str, int, str, str, int]]:
    """Every live run this board started, found without its process id (Linux; [] elsewhere): (thread, pid, log, run
    id, start time in clock ticks) of each process carrying this board's mark for a thread whose parent carries none
    of it, writing into a log of that thread. pids in skip are passed over."""
    if not sys.platform.startswith("linux"):
        return []
    found = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    logs = {str(config.LOGS), os.path.realpath(config.LOGS)}
    for name in names:
        if not name.isdigit() or int(name) in skip:
            continue
        pid = int(name)
        tid = peers.marked(pid)
        if not tid or tid == peers.UNKNOWN:
            continue
        up = peers._linux_parent(pid)
        if up is None or (up[0] and peers.marked(up[0]) == tid):
            continue                               # one of the run's own children
        out = _linux_fd1(pid)
        stem = pathlib.Path(out).stem
        if os.path.dirname(out) not in logs or not out.endswith(".jsonl") or not stem.startswith(f"{tid}-"):
            continue
        run = stem.split("-", 1)[1]
        if RUN_ID.fullmatch(run):
            found.append((tid, pid, out, run, up[1]))
    return found


def find_run(tid: str, skip: set[int] | frozenset[int] = frozenset()) -> tuple[int, str, str] | None:
    """(pid, log, run id) of a live run of thread tid this board started, found without its process id (Linux; None
    elsewhere and when there is none): a process carrying the thread's mark whose parent carries none of it, writing
    into a log of the thread. The newest such process when there are several; pids in skip are passed over."""
    found = [(started, pid, out, run) for t, pid, out, run, started in run_roots(skip) if t == tid]
    if not found:
        return None
    _, pid, out, run = max(found)
    return pid, out, run
