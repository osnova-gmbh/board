"""The shared state: SQLite loaded once at import (with its start-up clean-ups), the lock around it, saving it
and pushing it to the page (server-sent events), and the decisions log. Every module changes store.state in place."""
import atexit
import copy
import calendar
import collections
from contextvars import ContextVar
import datetime
import json
import logging
import operator
import os
import pathlib
import queue
import re
import sys
import threading
import time
import uuid
from itertools import compress, islice
from typing import Any
from . import config, orders, payload as page_payload, peers, quiet, senders
from .engines.caps import ANTIGRAVITY, CLAUDE, CODEX, FIXTURE, PI
from .db import (BoardStore, FinishedMessageConflict, MESSAGE_VIEW_FIELDS, SnapshotRows, SqliteBoardStore,
                 canonical, message_content, message_finished, verify_parity)

lock = threading.RLock()
listeners: list[queue.Queue[str]] = page_payload.feed.listeners   # the open pages' queues (board/payload.py)
procs: dict[str, Any] = {}   # thread id -> Popen


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def pending_file() -> pathlib.Path:
    """Where a save goes while state.json can't be replaced (another program holds it open): see save_and_push."""
    return config.STATE_FILE.with_name("state.pending.json")


def _journal():
    return config.STATE_FILE.parent / "send-queue"


_checkpoint_threads: set[str] = set()


def allocated_codes() -> set[str]:
    """Avoid reusing codes still present in the last durable snapshot."""
    return state["threads"].keys() | _checkpoint_threads


def record_send(repository: BoardStore, seq: int, msg, before, thread, receipt):
    """Commit the admission receipt and restart patch in one transaction."""
    data = {"message": msg, "set": {k: v for k, v in thread.items() if k not in before or v != before[k]},
            "remove": list(before.keys() - thread.keys())}
    if msg["thread"] not in _checkpoint_threads:
        # A newly created thread may itself still be waiting for its first snapshot.
        data["newThread"] = thread
    repository.enqueue(seq, data, receipt)


def _recover(got):
    seen = {m.get("id") for m in got["messages"] if isinstance(m, dict)}
    # Phase 1 journals precede every inbox admission.
    entries = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(_journal().glob("*.json"))]
    for entry in entries + board_store().recover_queue():
        msg = entry["message"]
        if msg["id"] in seen:
            continue
        if "newThread" in entry:
            got["threads"].setdefault(msg["thread"], entry["newThread"])
        if msg["thread"] not in got["threads"]:
            continue
        thread = got["threads"][msg["thread"]]
        thread.update(entry["set"])
        for key in entry["remove"]:
            thread.pop(key, None)
        got["messages"].append(msg)
        seen.add(msg["id"])
    for message in got["messages"]:
        if not message.get("principal"):
            message["principal"] = senders.legacy(message)
    from . import stops
    stops.normalize_state(got, now_iso=now())
    return got


_board_store_lock = threading.Lock()
# database path -> (signature, store or None, pin). On POSIX the pin is a read-only descriptor held open on
# that file: while it is open the kernel keeps the inode allocated (even after the file is deleted), so a
# new file at the same path never gets the same (dev, ino) and can't be mistaken for the cached one.
_board_stores: dict[str, tuple[tuple[str, int, int, int], SqliteBoardStore | None, int | None]] = {}
_stray_pins: list[int] = []


def _db_file_sig(path: pathlib.Path) -> tuple[str, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    # Windows: st_ctime_ns is the creation time, so a replaced file differs even at a reused file id.
    # POSIX: st_ctime_ns changes on every write, so it can't be part of the key; the pin above rules out
    # a reused inode number instead.
    created_ns = int(st.st_ctime_ns) if os.name == "nt" else 0
    return (str(path.resolve()), int(st.st_dev), int(st.st_ino), created_ns)


def _same_file(a: tuple[str, int, int, int], b: tuple[str, int, int, int]) -> bool:
    return a == b if os.name == "nt" else a[:3] == b[:3]


def _still_there(sig: tuple[str, int, int, int]) -> bool:
    try:
        st = os.stat(sig[0])
    except OSError:
        return False
    return (int(st.st_dev), int(st.st_ino)) == sig[1:3]


def _unpin(fd: int | None) -> None:
    # Only ever called for an inode that is no longer at its path: closing a descriptor drops this
    # process's POSIX (SQLite) locks on that inode, which must never happen to the live board.db.
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _remember_store(path: pathlib.Path, sig: tuple[str, int, int, int], repo: SqliteBoardStore) -> None:
    """Cache `repo` for the file `sig` describes (caller holds _board_store_lock)."""
    key = sig[0]
    entry = _board_stores.get(key)
    if entry is not None and _same_file(entry[0], sig):
        if entry[1] is None or entry[0] != sig:
            _board_stores[key] = (sig, repo, entry[2])  # same file, already pinned
        return
    pin: int | None = None
    if os.name != "nt":  # an open handle on Windows would block replacing or deleting board.db
        try:
            pin = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            st = os.fstat(pin)
        except OSError:
            if pin is not None:
                _stray_pins.append(pin)  # can't tell which file it is, so it is never closed
            return
        pinned = (key, int(st.st_dev), int(st.st_ino), 0)
        if not _same_file(pinned, sig):
            # The file changed again since `repo` was opened: pin the newer one without a store (the next
            # call opens one for it). Closing this descriptor could drop locks on the live file.
            sig, repo = pinned, None  # type: ignore[assignment]
    if entry is not None and not (pin is not None and entry[0][1:3] == sig[1:3]):
        _unpin(entry[2])  # its inode is gone from this path
    _board_stores[key] = (sig, repo, pin)
    for other, (osig, _, ofd) in list(_board_stores.items()):
        if other != key and not _still_there(osig):
            _unpin(ofd)  # a deleted or replaced database elsewhere (e.g. a finished test's folder)
            del _board_stores[other]


def ensure_decision_threads(repo: BoardStore) -> bool:
    """The decision records (the permission cards and their answers, board.db's permissions table) are read per thread
    (decisions.recorded_decisions: an answer stands for its thread until it closes), so each row names its thread by a
    foreign key to the threads table: an existing database without that key is upgraded here, once (the SQL stays in
    SqliteBoardStore.ensure_decision_threads). True when the table was rebuilt."""
    if not isinstance(repo, SqliteBoardStore):
        return False
    try:
        return repo.ensure_decision_threads()
    except OSError as e:          # a busy or read-only database: decided as before, tried again at the next open
        print("could not add the thread key to the decision records:", e, flush=True)
        return False


def board_store() -> BoardStore:
    """Select the persistence backend once; callers depend only on BoardStore."""
    db_path = config.STATE_FILE.with_name("board.db")
    sig = _db_file_sig(db_path)
    if sig is not None:
        with _board_store_lock:
            cached = _board_stores.get(sig[0])
            if cached is not None and cached[0] == sig and cached[1] is not None:
                return cached[1]
    repo = SqliteBoardStore(db_path)
    ensure_decision_threads(repo)
    new_sig = _db_file_sig(db_path)
    if new_sig is not None:
        with _board_store_lock:
            _remember_store(db_path, new_sig, repo)
    return repo


def preserve_finished(msg, *, carry_authority=False):
    """Keep committed history when an explicit retry/review delivery continues it.

    Existing callers retain their live object; it gets a fresh identity, while
    the previous record remains in history. This does not submit any agent turn.
    """
    with lock:
        if not message_finished(msg):
            return
        index = next((i for i, item in enumerate(state["messages"]) if item is msg), None)
        if index is None:
            return  # detached planning inputs are not persisted message identities
        previous = copy.deepcopy(msg)
        msg["id"] = uuid.uuid4().hex
        msg["supersedes"] = previous["id"]
        msg["principal"] = "board"
        msg["auto"] = True  # a continuation is not another message or approval from the user
        if carry_authority:
            previous["retried"] = msg["id"]  # old failures must not offer a second automatic retry
        state["messages"].insert(index, previous)
        if carry_authority:
            from . import grants
            grants.continue_message(state["threads"][msg["thread"]], previous["id"], msg["id"])


_committed_finished_ids: set[str] = set()


def _record_committed_finished(data: dict[str, Any], prior_messages: Any = None) -> None:
    msgs = data.get("messages") or ()
    if prior_messages is not None and msgs is prior_messages:
        return
    if (isinstance(msgs, SnapshotRows) and prior_messages is not None
            and msgs.base is not None and msgs.base is getattr(prior_messages, "token", None)
            and msgs.dirty is not None and len(msgs) >= len(prior_messages)):
        can_update = True
        for i in msgs.dirty:
            if i < len(prior_messages):
                old_m = prior_messages[i]
                new_m = msgs[i]
                if isinstance(old_m, dict) and message_finished(old_m):
                    if not (isinstance(new_m, dict) and message_finished(new_m) and new_m.get("id") == old_m.get("id")):
                        can_update = False
                        break
        if can_update:
            for i in msgs.dirty:
                m = msgs[i]
                if isinstance(m, dict) and m.get("id") is not None and message_finished(m):
                    _committed_finished_ids.add(str(m["id"]))
            return
    _committed_finished_ids.clear()
    for m in msgs:
        if isinstance(m, dict) and m.get("id") is not None and message_finished(m):
            _committed_finished_ids.add(str(m["id"]))


def is_committed_finished(msg: dict[str, Any]) -> bool:
    """True when msg's current identity is already committed as a finished row in board.db."""
    if not message_finished(msg):
        return False
    mid = msg.get("id")
    return mid is not None and str(mid) in _committed_finished_ids


def load() -> dict[str, Any]:
    """Load persisted state from board.db, falling back to legacy state.json/state.pending.json only before migration."""
    repository = board_store()
    if isinstance(repository, SqliteBoardStore):
        from . import cloudturns
        cloudturns.migrate_legacy(repository.path.parent)
        repository.backfill_principals()
    saved = repository.read_state()
    if saved is not None:
        _record_committed_finished(saved)
        return _recover(saved)
    found = []
    for f in (config.STATE_FILE, pending_file(), config.STATE_FILE.with_suffix(".tmp")):
        try:
            found.append((f.stat().st_mtime, f is config.STATE_FILE, f))
        except OSError:
            continue
    for _, _, f in sorted(found, reverse=True):
        try:
            got = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(got, dict) and isinstance(got.get("threads"), dict):
            if f != config.STATE_FILE:
                print(f"state: loaded {f.name}, newer than state.json (a save could not replace it)", flush=True)
            if got.get("boardStore") == "sqlite-v1":
                raise RuntimeError("Compact state.json requires board.db; restore the database or import a full export")
            got.setdefault("messages", [])
            got.setdefault("permissions", [])
            return _recover(got)
    return _recover({"threads": {}, "messages": [], "permissions": [], "alwaysAllowed": {}})


CANARY = os.environ.get("BOARD_CANARY") == "1"
state = {"threads": {}, "messages": [], "permissions": []} if CANARY else load()


def _attach_identities() -> None:
    """Enrich the running Board once. Keep load() lossless for raw snapshots and exports."""
    from . import thread_ids
    repo = board_store()
    ids = repo.thread_ids() if isinstance(repo, SqliteBoardStore) else {}
    for code, t in state["threads"].items():
        t["displayId"] = code
        t["uuid"] = ids.get(code) or thread_ids.identity(t.get("uuid"))


if not CANARY:
    _attach_identities()



def check_settings(t: dict) -> None:
    """A thread's settings as they may be: state.json is a file other programs can write, so what it says about a
    thread's permission mode, allowed tools and folder is checked at load, never trusted."""
    if t.get("mode") not in config.SETTING_MODES:
        t["mode"] = "default"
    allowed = t.get("allowed")
    t["allowed"] = [x for x in allowed if isinstance(x, str) and x.strip() and len(x) <= 200 and "," not in x] \
        if isinstance(allowed, list) else []
    for k in ("cwd", "where"):
        if k in t and not isinstance(t[k], str):
            t[k] = ""
    cwd = t.get("cwd")
    if t.get("driver") != "board" or not cwd:
        return
    try:
        if not config.is_unc(cwd) and not config.is_unc(os.path.realpath(cwd)):
            return
    except (OSError, ValueError):
        t["driver"], t["driverNote"] = "", "its folder path is invalid"
    else:
        t["driver"], t["driverNote"] = "", "its folder is a network path: the board doesn't run agents there"


for _t in state["threads"].values():
    check_settings(_t)
for _t in state["threads"].values():      # "paused" no longer exists: idle and unfinished means it needs you
    if _t.get("status") in ("paused", "stuck"):
        _t["status"] = "need"
    # steering left from a run of another engine (a Codex thread that moved to Claude, 4 Dec): off. A runner of the
    # thread's own engine stays: it may still be running, and messages sent to it steer it (board/steer.py)
    _eng = _t.get("engine") if _t.get("engine") in (CODEX, PI, ANTIGRAVITY, FIXTURE) else CLAUDE
    if _t.get("runnerEngine", CODEX) != _eng:
        _t["runner"] = False
        _t.pop("steerDir", None)
def steer_taken(t: dict[str, Any] | None, mid: object) -> bool:
    """The running agent's runner took this steered message: it renames the file it was handed to .taken (steer_runner.py),
    and the agent has the text from then on, whatever the board saw of it."""
    d = (t or {}).get("steerDir")
    return bool(d and mid and pathlib.Path(str(d), f"{mid}.taken").exists())


for _m in state["messages"]:              # messages "steered" into a run that is gone: given to the agent, or still waiting
    _t = state["threads"].get(_m["thread"]) or {}
    if _m.get("state") == "steering" and _t.get("run") != "running":
        if steer_taken(_t, _m.get("id")):
            _m.update(state="steered", steeredAt=_m.get("steeredAt") or now(), noReply=True)   # the agent has it: never sent again
        else:
            # an answer of the thread names its order id: the agent had read it, so it is not delivered a second time
            _m["state"] = "answered" if orders.answered_in(state["messages"], _m) else "queued"


def _alive(pid: int) -> bool | None:
    """Is there a process pid? None when this system can't say (then it may be there)."""
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None if ctypes.GetLastError() == 5 else False  # type: ignore[attr-defined]  # 5: access denied
        try:
            code = ctypes.c_ulong()
            return code.value == 259 if k32.GetExitCodeProcess(h, ctypes.byref(code)) else None   # 259: STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, OverflowError):
        return None


def gone(t: dict[str, Any]) -> bool:
    """The run's process is surely gone: its number now belongs to another process (it started at another time), or
    no process has it. Anything the system can't say counts as still there (13 Dec: a run set idle on an unsure check
    was continued as cut off, a second run beside the live one). A run whose start time was never saved and whose
    process is gone is not "gone" here: it is re-attached and its log read to its end, as before."""
    pid, was = t.get("pid"), t.get("pidStarted")
    if not was or not isinstance(pid, int):
        return False
    now_started = peers.started(pid)
    if now_started is not None:
        return now_started != was
    return _alive(pid) is False


CUT_OFF_ANSWER = "the run ended while the board was down."


def _find_pidless_run(tid: str, known: set[int]) -> tuple[int, str, str] | None:
    from . import adopt
    return adopt.find_run(tid, skip=known)


def _watchdog_sync_at_start():
    """BOARD_SPLIT_DAEMONS=1: runs board-watchdog owns are its own; this board neither re-attaches nor cuts them off."""
    from .daemons import watchdog as split
    if CANARY or not split.split_daemons_enabled():
        return split.RunLeaseSync(frozenset(), frozenset(), False)
    return split.sync_run_leases_into_state(board_store(), state, CUT_OFF_ANSWER)


_WATCHDOG_AT_START = _watchdog_sync_at_start()


def _forget_previous_boot() -> list[str]:
    """After a reboot of the machine, no run saved as running can still be going, and its process id may now belong
    to another process that started at a similar moment of the new boot. Such ids are dropped, so the run counts as
    cut off (continued by app.continue_cut_off, a cloud run re-attached to its session) and never as a live one the
    board watches forever. Returns the threads whose run was from the previous boot."""
    boot, was = peers.boot_id(), state.get("bootId")
    if CANARY or not boot:
        return []
    state["bootId"] = boot
    if not was or was == boot:
        return []
    dropped = []
    for tid, t in state["threads"].items():
        if tid in _WATCHDOG_AT_START.managed or not isinstance(t.get("pid"), int):
            continue
        t.pop("pid", None)
        t.pop("pidStarted", None)
        if t.get("run") == "running":
            dropped.append(tid)
    return dropped


REBOOTED_RUNS = _forget_previous_boot()
REATTACH = []
_known = {t["pid"] for t in state["threads"].values() if isinstance(t.get("pid"), int) and t.get("run") == "running"}
for tid, t in state["threads"].items():   # re-attach to agents still running from before a restart
    if t.get("run") == "running" and tid not in _WATCHDOG_AT_START.managed:
        m = next((m for m in reversed(state["messages"]) if m["thread"] == tid and m["state"] == "running"), None)
        if m and not t.get("pid"):
            # its start was under way when the board stopped: its process id was never saved. A process of it that
            # runs is found by its mark (board/adopt.py) and re-attached; never continued beside it as cut off
            got = _find_pidless_run(tid, _known)
            if got:
                t["pid"], t["log"], t["runId"] = got
                t["pidStarted"] = peers.started(got[0])
                _known.add(got[0])
        _pid = t.get("pid")
        _log_dead = (isinstance(_pid, int) and bool(t.get("log"))
                     and not pathlib.Path(str(t["log"])).is_file() and _alive(_pid) is False)
        if m and _pid and t.get("log") and not gone(t) and not _log_dead:
            REATTACH.append((tid, m, _pid, t["log"]))
        else:
            t["run"] = "idle"
            if m and m.get("answer"):
                m.update(state="answered", live="", answeredAt=m.get("answeredAt") or now())
                if t.get("cutOff") == m["id"]:
                    t.pop("cutOff")
            elif m:                              # its process ended while no board was there to read it: the board
                m.update(state="stopped", live="", answeredAt=now(),     # goes on with it at start (app.continue_cut_off)
                         answer=CUT_OFF_ANSWER)
                t["cutOff"] = m["id"]


def _stop_orphan(pid: int) -> bool:
    """SIGTERM to a run's own process group (runs.spawn starts each run in a new session): its children go with it."""
    if sys.platform == "win32":
        return False                               # adopt.run_roots finds none there
    import signal
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True


def _orphan_runs() -> list[dict[str, Any]]:
    """Runs this board started that the saved state does not hold (Linux: found by their mark, board/adopt.py). The
    board was killed between starting a run and saving it: the state still has the run's message queued (or cut off
    above), and the process went on under init. Such a run is adopted as its thread's run, as a re-attached one is;
    one the board can't take (its thread is gone or done, or the thread already holds a live run) is stopped, so it
    never works beside another. Returns the decisions to log."""
    from . import adopt
    notes: list[dict[str, Any]] = []
    held = {r[0] for r in REATTACH} | _WATCHDOG_AT_START.managed
    roots = sorted(adopt.run_roots(skip=_known), key=lambda r: r[4], reverse=True)      # newest first
    for tid, pid, log, run, _started in roots:
        if tid in _WATCHDOG_AT_START.managed:
            continue                               # board-watchdog's run: never adopted, never stopped here
        t = state["threads"].get(tid)
        m = None
        if t is not None and tid not in held and t.get("run") != "running" and t.get("status") != "done":
            m = next((x for x in state["messages"] if x["thread"] == tid and x["id"] == t.get("cutOff")), None) \
                or next((x for x in state["messages"] if x["thread"] == tid and x["state"] == "queued"), None)
        if m is not None and t is not None:
            t.update(run="running", status="working", pid=pid, pidStarted=peers.started(pid), log=log, runId=run)
            if t.get("cutOff") == m["id"]:
                t.pop("cutOff", None)
                m.pop("answer", None)
                m.pop("answeredAt", None)
            m.update(state="running", live="", startedAt=m.get("startedAt") or now())
            REATTACH.append((tid, m, pid, log))
            held.add(tid)
            _known.add(pid)
            notes.append({"thread": tid, "decision": "run-adopted", "source": "board", "pid": pid, "run": run,
                          "reason": "a run of this thread was still going after the board was killed, unknown to the saved state"})
            continue
        if not _stop_orphan(pid):
            continue
        notes.append({"thread": tid, "decision": "orphan-run-stopped", "source": "board", "pid": pid, "run": run,
                      "reason": "a run the board started was still going after a restart, and its thread "
                                + ("is gone" if t is None else "is done" if t.get("status") == "done" else "already has its run")})
    return notes


_START_NOTES = _orphan_runs() if not CANARY else []
_START_NOTES += [{"thread": _tid, "decision": "run-from-previous-boot", "source": "board",
                  "reason": "the machine restarted while this run was going: it counts as cut off and goes on by itself"}
                 for _tid in REBOOTED_RUNS]
_live = {r[0] for r in REATTACH} | _WATCHDOG_AT_START.managed_running(state)
if isinstance(state.get("logCarry"), dict):   # the reading places of runs that are not re-attached: of no use any more
    for _tid in [k for k in state["logCarry"] if k not in _live]:
        state["logCarry"].pop(_tid, None)
for _t in state["threads"].values():      # a decision that was being made when the board stopped: decided again at
    if _t.pop("deciding", None):          # start (app.redecide_cut_off); this line shows only if that can't take it
        _t["needs"] = _t.get("asked") or ""   # decided again at start (app.redecide_cut_off): nothing is asked
        _t["redecideAtStart"] = True
    if str(_t.get("needs") or "").startswith("the run broke off: the board continues it") and not _t.get("autoContinue"):
        # no dated retry is kept for it (runs.AUTO_BACKOFF): nothing continues it, so don't say something will
        _t["needs"] = "the run broke off: continue it, or ask where it stood"
for _rid, _r in state["threads"].items():  # a thread whose review thread is still open waits for it: not "needs you"
    _p = state["threads"].get(_r.get("reviewOf") or "")
    if _r.get("kind") == "review" and not _r.get("reviewDone") and _rid in _live and _p:
        _p["waitingReview"] = _rid
        if (re.match(r"(?i)^\s*(nothing|none|no decision|-|$)", _p.get("needs") or "") or _p.get("status") == "working"
                or _p.get("complete")):
            _p["status"] = "working"
for _tid, _t in state["threads"].items():  # "working" only while a run is really going (its own, or its open review's)
    if _t.get("status") == "working" and _tid not in _live and _t.get("waitingReview") not in _live:
        _t["status"] = "need"
for _m in state["messages"]:             # a summary being written when the board stopped: no thread waits for it now
    _m.pop("summarizing", None)
for _t in state["threads"].values():
    _t.pop("needAfterSummary", None)
for _p in state["permissions"]:          # questions from runs that no longer exist are dropped
    if _p.get("state") in ("waiting", "deciding") and _p.get("thread") not in _live:
        _p["state"] = "expired"


def clear_expired_snoozes() -> bool:
    """A snooze that has run out leaves no snoozeUntil behind, so nothing sorts or shows the thread as snoozed (T58).
    Called under the lock (or before the server starts). True if anything changed."""
    if CANARY:
        return False
    cut = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    gone = [t for t in state["threads"].values() if "snoozeUntil" in t and not (str(t.get("snoozeUntil") or "") > cut)]
    for t in gone:
        t.pop("snoozeUntil", None)
    return bool(gone)


def drop_probe_prefix(tid: str) -> bool:
    """A probe whose result is in and that keeps getting work is a work thread now: its title loses "probe: " (T51).
    Called under the lock (or before the server starts). True if the title changed."""
    t = state["threads"].get(tid) or {}
    title = t.get("title") or ""
    if t.get("kind") != "probe" or not t.get("probeDone") or not title.lower().startswith("probe:"):
        return False
    work = [m for m in state["messages"] if m["thread"] == tid and not m.get("review") and m.get("state") != "deleted"]
    if len(work) < 2:                         # only the probe's own question so far
        return False
    t["title"] = title[len("probe:"):].strip() or title
    return True


clear_expired_snoozes()
for _tid in list(state["threads"]):
    drop_probe_prefix(_tid)


def keep_orch_buttons() -> bool:
    """The orchestrator relays questions from many threads, one answer each; the thread's buttons belong to its latest
    answer. Save them on that answer, so an earlier question keeps its own buttons after a newer answer came (4 Dec).
    Only while the orchestrator rests: during a run or a decision the buttons may still be the previous answer's."""
    t = state["threads"].get("ORCH")
    if not t or not t.get("options") or t.get("run") == "running" or t.get("deciding"):
        return False
    for m in reversed(state["messages"]):
        if m.get("thread") == "ORCH" and m.get("answer") and m.get("state") != "deleted":
            if m.get("summary") and m.get("options") != t["options"]:
                m["options"] = [dict(o) for o in t["options"]]
                return True
            return False
    return False


LIVE_KEEP_S = 300      # a finished run's live text is shown only while its summary is written (the page: 4 min)
_last_drop_live_s = 0.0


def drop_old_live(*, min_interval_s: float = 0.0) -> None:
    """A run's live text (up to 4000 characters) only matters while it runs and while its summary is written; kept on
    every message it made up 4 MB of the state the page receives on every change (11 Dec). Called under the lock."""
    global _last_drop_live_s
    now = time.time()
    if min_interval_s > 0.0 and now - _last_drop_live_s < min_interval_s:
        return
    _last_drop_live_s = now
    for m in state["messages"]:
        if m.get("live") and m.get("state") not in ("running", "steering", "queued", "intake") \
                and now - ts(m.get("answeredAt") or m.get("at")) > LIVE_KEEP_S:
            m.pop("live", None)


_save_generation = 0
_live_only = ContextVar("live_only", default=False)
_live_tids: ContextVar[frozenset[str] | None] = ContextVar("live_tids", default=None)


def _tid_set(tids: Any) -> frozenset[str] | None:
    """The thread ids a caller names (one id, or any iterable of them); None for none named."""
    if tids is None:
        return None
    if isinstance(tids, str):
        return frozenset((tids,))
    return frozenset(str(t) for t in tids if t is not None)


@quiet.doing("save", "board.db")
def save_and_push(tids: Any = None):
    """Save the state and push what changed to the open pages. tids (one thread id or several): the change touched
    only those threads, so the pages get just their rows (payload.Feed.publish_threads, a few ms) instead of a rebuild
    of the whole page state (hundreds of ms under the lock on a board of thousands of threads); the background writer
    compares only their rows too. Anything else that changed reaches the pages and board.db with the next full save
    (every save without tids) and at the latest within RECONCILE_S / FULL_SNAPSHOT_S. Omitted: as before, all of it."""
    if CANARY:
        return
    named = _tid_set(tids)
    with lock:
        expired = clear_expired_snoozes()
        live_only = _live_only.get() and not expired
        live_tids = _live_tids.get() if live_only else None
        if named is not None and not live_only:
            live_tids = named
        if not live_only:
            from . import cycle
            cycle.transition(state)
        orch_changed = False
        if not live_only or live_tids is None or "ORCH" in live_tids:
            orch_changed = keep_orch_buttons()
        # Pruning finished runs' live text walks every message: at most every 30 s (it only trims what pages hide).
        drop_old_live(min_interval_s=30.0)
        # Retire unsafe global grants inherited from an older board on the next save.
        allowed = state.get("alwaysAllowed")
        if isinstance(allowed, dict) and isinstance(allowed.get("classes"), dict):
            from . import grants
            for name in grants.NO_ALWAYS:
                allowed["classes"].pop(name, None)
        feed = page_payload.feed
        hint: frozenset[str] | None = None
        if live_tids is not None and not expired:
            if orch_changed:
                live_tids = live_tids | {"ORCH"}       # keep_orch_buttons changed ORCH's message: its row goes along
            hint = live_tids
        if hint is not None and feed.ready:
            feed.publish_threads(state, hint, live_only=live_only)
            if not live_only:
                _reconcile_soon()
        else:
            feed.publish(state, live_only=live_only)
            _reconcile_cancel()
    persist(hint, _hinted=True)


# A save that pushed only the threads it named leaves a change elsewhere (a parent's title, a time-driven tab) for the
# next full push: when no save without tids comes within RECONCILE_S, one full push (no write) brings the pages level.
RECONCILE_S = 3.0
_reconcile_lock = threading.Lock()
_reconcile: list[threading.Timer | None] = [None]


def _reconcile_now() -> None:
    with _reconcile_lock:
        _reconcile[0] = None
    if CANARY:
        return
    with lock:
        page_payload.feed.publish(state, live_only=True)


def _reconcile_soon() -> None:
    with _reconcile_lock:
        if _reconcile[0] is None:
            timer = threading.Timer(RECONCILE_S, _reconcile_now)
            timer.daemon = True
            _reconcile[0] = timer
            timer.start()


def _reconcile_cancel() -> None:
    """A full push just went out: a pending reconcile has nothing left to do."""
    with _reconcile_lock:
        timer = _reconcile[0]
        _reconcile[0] = None
    if timer is not None:
        timer.cancel()


# The server coalesces saves. Startup, offline tools and final shutdown save synchronously.
background = False
_dirty = threading.Event()
_disk = threading.Lock()


# Which threads changed since board.db last committed, so the writer can compare only their rows (_snapshot's hint).
# Every mark gets a number; a snapshot taken under the lock covers every mark up to the number current then. A mark
# without threads (any save that names none, persist() from elsewhere) asks for the full comparison.
_hint_lock = threading.Lock()
_mark = [0]
_hint_marks: dict[str, int] = {}
_full_mark = [0]
_committed_cut = [0]


def _note_dirty(tids: frozenset[str] | None) -> None:
    with _hint_lock:
        _mark[0] += 1
        if tids is None or not tids:
            _full_mark[0] = _mark[0]
        else:
            for tid in tids:
                _hint_marks[tid] = _mark[0]


def _pending_hint() -> tuple[int, frozenset[str] | None]:
    """(the current mark, the threads changed since the committed snapshot; None: compare everything)."""
    with _hint_lock:
        cut = _mark[0]
        done = _committed_cut[0]
        if _full_mark[0] > done:
            return cut, None
        hint = frozenset(tid for tid, n in _hint_marks.items() if n > done)
        return cut, (hint or None)


def _committed_through(cut: int) -> None:
    with _hint_lock:
        if cut > _committed_cut[0]:
            _committed_cut[0] = cut
            if len(_hint_marks) > 256:
                for tid in [t for t, n in _hint_marks.items() if n <= cut]:
                    del _hint_marks[tid]


def persist(tids: Any = None, *, _hinted: bool = False):
    """Have the state written to board.db (the writer, or now without one). tids: only those threads changed."""
    if background:
        _note_dirty(tids if _hinted else _tid_set(tids))
        _dirty.set()
    else:
        flush(cache=False)


def dirty_pending() -> bool:
    return bool(background and _dirty.is_set())


def db_synced(repository: Any) -> bool:
    return bool(isinstance(repository, SqliteBoardStore) and _database == repository.path and not dirty_pending())


CACHE_INTERVAL = 60.0
_cache_at = 0.0
_writer_id = uuid.uuid4().hex
_committed: dict[str, Any] = {}
_database: pathlib.Path | None = None


_MISSING = object()


def _same(value, old):
    # JSON distinguishes true, 1 and 1.0, unlike Python container equality.
    if value is old:
        return True
    if type(value) is not type(old):
        return False
    if isinstance(value, dict):
        if len(value) != len(old):
            return False
        for k, v in value.items():
            ov = old.get(k, _MISSING)
            if ov is _MISSING:
                return False
            if v is ov:
                continue
            if type(v) is not type(ov):
                return False
            if isinstance(v, (dict, list)):
                if not _same(v, ov):
                    return False
            elif v != ov:
                return False
        return True
    if isinstance(value, list):
        if len(value) != len(old):
            return False
        for a, b in zip(value, old, strict=True):
            if a is b:
                continue
            if type(a) is not type(b):
                return False
            if isinstance(a, (dict, list)):
                if not _same(a, b):
                    return False
            elif a != b:
                return False
        return True
    return value == old


_snapshot_specs: dict[int, dict[str, Any]] = {}


def _num_paths(obj: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], type]] | None:
    t = type(obj)
    if t is bool or t is int or t is float:
        return [(prefix, t)]
    if t is dict:
        out: list[tuple[tuple[Any, ...], type]] = []
        for k, v in obj.items():
            if type(k) is not str:
                return None
            sub = _num_paths(v, (*prefix, k))
            if sub is None:
                return None
            out.extend(sub)
        return out
    if t is list:
        out = []
        for idx, x in enumerate(obj):
            sub = _num_paths(x, (*prefix, idx))
            if sub is None:
                return None
            out.extend(sub)
        return out
    if t is str or obj is None:
        return []
    return None


_spec_intern: dict[Any, Any] = {}
SPEC_INTERN_MAX = 20000


def _compile_spec(obj: Any) -> Any:
    """Precompute numeric/bool leaf type assertions for an immutable snapshot dict.
    Returns None (no numeric/bool leaves), tuple of (path, type), or False (fallback to _same).
    Rows of one shape share one spec object (interned): 40k rows of a few shapes keep a few specs, not 40k."""
    if type(obj) is not dict:
        return False
    paths = _num_paths(obj)
    if paths is None:
        return False
    if not paths:
        return None
    spec = tuple(paths)
    got = _spec_intern.get(spec)
    if got is None:
        if len(_spec_intern) >= SPEC_INTERN_MAX:
            _spec_intern.clear()
        _spec_intern[spec] = got = spec
    return got


def _same_with_spec(value: Any, old: Any, spec: Any) -> bool:
    if value is old:
        return True
    if spec is False:
        return _same(value, old)
    if type(value) is not dict or value != old:
        return False
    if spec is None:
        return True
    for path, kt in spec:
        if len(path) == 1:
            if type(value[path[0]]) is not kt:
                return False
            continue
        cur = value
        for step in path:
            cur = cur[step]
        if type(cur) is not kt:
            return False
    return True


_by_thread = operator.methodcaller("get", "thread")


def _row_suspects(value: list[Any], live: list[Any], row_tids: list[Any] | None, nrows: int,
                  hint: frozenset[str]) -> tuple[list[int], list[Any]] | None:
    """Positions below nrows that a hinted snapshot must compare: where the list no longer holds the same row object
    it held at the last snapshot, or the row belongs to a hinted thread; and each position's thread for the next one.
    row_tids: the threads of the rows at the last snapshot (built here once when missing). C-level passes; None when
    the rows aren't all dicts with hashable threads."""
    try:
        if row_tids is None or len(row_tids) != nrows:
            row_tids = list(map(_by_thread, live))
        moved = list(compress(range(nrows), map(operator.is_not, value, live)))
        hinted = compress(range(nrows), map(hint.__contains__, row_tids))
        suspects = sorted(set(hinted).union(moved))
        tids_now = row_tids if not moved else list(row_tids)
        for i in moved:
            tids_now[i] = value[i].get("thread")
        tids_now.extend(map(_by_thread, islice(value, nrows, None)))
        return suspects, tids_now
    except (AttributeError, TypeError):
        return None


def _snapshot(current, previous, hint: frozenset[str] | None = None):
    """Callers mutate plain nested dicts through retained aliases. Compare in
    memory under lock, copying only dirty rows. Published snapshots are immutable.

    hint (the background writer only): the threads whose rows changed since `previous` was taken. Rows of other
    threads are reused without comparing them when the state still holds the very same row object at the same place
    as at that snapshot (a C-level identity pass). A row changed in place without its thread being named is caught by
    the next full comparison (any save without tids, at the latest FULL_SNAPSHOT_S later)."""
    def freeze(row, old):
        return old if _same(row, old) else copy.deepcopy(row)

    prev_meta = _snapshot_specs.get(id(previous)) if previous else None
    prev_live = prev_meta.get("live") if (prev_meta and hint is not None) else None
    new_meta: dict[str, Any] = {}
    new_live: dict[str, Any] = {}
    snap: dict[str, Any] = {}
    for key, value in current.items():
        if key == "threads":
            prior = previous.get(key, {})
            prev_t_specs = prev_meta.get("threads") if prev_meta else None
            live_t = prev_live.get("threads") if prev_live is not None else None
            new_t_specs: dict[str, Any] = {}
            out_threads: dict[str, Any] = {}
            for tid, t in value.items():
                old_t = prior.get(tid)
                if old_t is not None and prev_t_specs is not None and tid in prev_t_specs:
                    spec = prev_t_specs[tid]
                    if live_t is not None and tid not in hint and live_t.get(tid) is t:   # type: ignore[operator]
                        out_threads[tid] = old_t
                        new_t_specs[tid] = spec
                        continue
                    if _same_with_spec(t, old_t, spec):
                        out_threads[tid] = old_t
                        new_t_specs[tid] = spec
                        continue
                elif old_t is not None and _same(t, old_t):
                    out_threads[tid] = old_t
                    new_t_specs[tid] = _compile_spec(old_t)
                    continue
                cloned = copy.deepcopy(t)
                out_threads[tid] = cloned
                new_t_specs[tid] = _compile_spec(cloned)
            snap[key] = out_threads
            new_meta["threads"] = new_t_specs
            new_live["threads"] = dict(value) if isinstance(value, dict) else None
        elif key in ("messages", "permissions"):
            rows = previous.get(key, [])
            prev_r_specs = prev_meta.get(key) if prev_meta else None
            nrows = len(rows)
            specs_ok = prev_r_specs is not None and len(prev_r_specs) == nrows
            live_r = prev_live.get(key) if prev_live is not None else None
            found = (_row_suspects(value, live_r, prev_live.get(key + ":tids"), nrows, hint)  # type: ignore[arg-type,union-attr]
                     if specs_ok and live_r is not None and len(live_r) == nrows and len(value) >= nrows
                     else None)
            if found is not None:
                suspects, new_live[key + ":tids"] = found
                dirty = [i for i in suspects if not _same_with_spec(value[i], rows[i], prev_r_specs[i])]  # type: ignore[index]
                dirty.extend(range(nrows, len(value)))
            elif specs_ok:
                dirty = [
                    i for i, m in enumerate(value)
                    if i >= nrows or not _same_with_spec(m, rows[i], prev_r_specs[i])  # type: ignore[index]
                ]
            else:
                dirty = [i for i, m in enumerate(value) if i >= nrows or not _same(m, rows[i])]
            if not dirty and nrows == len(value) and isinstance(rows, SnapshotRows):
                snap[key] = rows
                new_meta[key] = prev_r_specs if specs_ok else [_compile_spec(r) for r in rows]
            else:
                updated = SnapshotRows(rows[:len(value)], rows, dirty)
                if specs_ok:
                    new_r_specs = list(prev_r_specs[:len(value)])  # type: ignore[index]
                else:
                    new_r_specs = [_compile_spec(r) for r in updated]
                if len(new_r_specs) < len(value):
                    new_r_specs.extend([False] * (len(value) - len(new_r_specs)))
                for i in dirty:
                    # Only startup migration may infer authorship from historical text.
                    if key == "messages" and not value[i].get("principal"):
                        value[i]["principal"] = "unknown"
                    cloned = copy.deepcopy(value[i])
                    updated[i:i + 1] = [cloned]
                    new_r_specs[i] = _compile_spec(cloned)
                snap[key] = updated
                new_meta[key] = new_r_specs
            new_live[key] = list(value) if isinstance(value, list) else None
        else:
            snap[key] = freeze(value, previous.get(key))
    new_meta["live"] = new_live
    if len(_snapshot_specs) > 2:
        keep = _snapshot_specs.get(id(_committed))
        _snapshot_specs.clear()
        if keep is not None:
            _snapshot_specs[id(_committed)] = keep
    _snapshot_specs[id(snap)] = new_meta
    return snap


WRITER_BACKOFF_BASE = 1.0
WRITER_BACKOFF_MAX = 30.0
MAX_CONFLICT_ISOLATIONS = 64
save_fault: dict[str, Any] = {}         # visible board.db writer/conflict fault status (under lock)
_fault_lock = threading.Lock()          # lightweight lock for lock-free /api/health fault reads (never nests store.lock)
_isolated_conflicts: dict[str, dict[str, Any]] = {}   # row_id -> isolated committed content & metadata (under _disk)
_writer_stop = threading.Event()


def _message_row_ids(rows: list[Any]) -> list[str]:
    counts: dict[str, int] = {}
    out: list[str] = []
    for item in rows:
        identity = SnapshotRows.identity(item)
        occ = counts.get(identity, 0)
        counts[identity] = occ + 1
        out.append(str(uuid.uuid5(uuid.NAMESPACE_URL, canonical(["messages", identity, occ]))))
    return out


def _isolated_snapshot() -> list[dict[str, Any]]:
    """Snapshot isolated conflict metadata (callers holding _disk pass this to _sync_save_fault outside _disk)."""
    return [
        {k: entry[k] for k in ("rowKey", "messageId", "thread", "fields", "error", "since", "at", "count")}
        for entry in _isolated_conflicts.values()
    ]


def _sync_save_fault(*, transient: dict[str, Any] | None = None, clear_transient: bool = False,
                     isolated: list[dict[str, Any]] | None = None) -> None:
    """Mirror isolated conflict metadata and/or transient writer errors into save_fault under lock."""
    if isolated is None:
        isolated = _isolated_snapshot()
    cleared_summary = ""
    with lock:
        with _fault_lock:
            prev_had = bool(save_fault)
            if transient is not None:
                since = str(save_fault.get("since") or transient["at"])
                count = int(save_fault.get("count") or 0) + 1
                save_fault.clear()
                save_fault.update(
                    kind=transient["kind"],
                    since=since,
                    at=transient["at"],
                    count=count,
                    error=transient["error"],
                    backoffSec=transient["backoffSec"],
                    isolated=isolated,
                )
                return
            if not clear_transient and save_fault and save_fault.get("kind") != "finished_message_conflict":
                save_fault["isolated"] = isolated
                return
            if isolated:
                latest = isolated[-1]
                since = min(str(e["since"]) for e in isolated)
                total = sum(int(e["count"]) for e in isolated)
                save_fault.clear()
                save_fault.update(
                    kind="finished_message_conflict",
                    since=since,
                    at=latest["at"],
                    count=total,
                    error=latest["error"],
                    messageId=latest["messageId"],
                    thread=latest["thread"],
                    fields=list(latest["fields"]),
                    isolated=isolated,
                )
            elif prev_had:
                cleared_summary = str(save_fault.get("error") or save_fault.get("kind") or "save fault")
                save_fault.clear()
    if cleared_summary:
        print(f"board.db save fault cleared ({cleared_summary})", flush=True)
        log_decision({"thread": "ORCH", "decision": "save-fault-cleared", "source": "rule",
                      "reason": f"board.db save fault cleared: {cleared_summary}"})


def _record_writer_fault(exc: Exception, backoff: float) -> None:
    _sync_save_fault(transient={
        "kind": type(exc).__name__,
        "at": now(),
        "error": str(exc)[:400],
        "backoffSec": round(backoff, 2),
    })


def _apply_isolated_conflicts(snap: dict[str, Any], prior_rows: list[Any]) -> None:
    """Substitute committed content for previously isolated finished-message conflicts so healthy writes succeed."""
    if not _isolated_conflicts:
        return
    rows = snap.get("messages")
    if not isinstance(rows, list):
        return
    rids = _message_row_ids(rows)
    by_rid = {rid: idx for idx, rid in enumerate(rids)}
    changed = False
    healed: list[str] = []
    updated_rows = list(rows)
    for rid, entry in list(_isolated_conflicts.items()):
        idx = by_rid.get(rid)
        if idx is None:
            healed.append(rid)
            continue
        item = updated_rows[idx]
        if not isinstance(item, dict):
            healed.append(rid)
            continue
        current_fp = canonical(message_content(item))
        if current_fp == entry["committedFingerprint"]:
            healed.append(rid)
            continue
        if current_fp != entry["fingerprint"]:
            # A different mutation occurred on this row; let the DB check validate/re-isolate it cleanly.
            healed.append(rid)
            continue
        sanitized = {**entry["content"], **{k: v for k, v in item.items() if k in MESSAGE_VIEW_FIELDS}}
        if idx < len(prior_rows) and _same(sanitized, prior_rows[idx]):
            updated_rows[idx] = prior_rows[idx]
        else:
            updated_rows[idx] = sanitized
        changed = True
    for rid in healed:
        _isolated_conflicts.pop(rid, None)
    if changed:
        snap["messages"] = SnapshotRows(updated_rows)


def _isolate_conflict(repository: SqliteBoardStore, snap: dict[str, Any], exc: FinishedMessageConflict) -> bool:
    """Replace one illegally mutated finished message in snap with its committed DB content and record save_fault."""
    rows = snap.get("messages")
    if not exc.row_id or not isinstance(rows, list):
        return False
    rids = _message_row_ids(rows)
    idx = next((i for i, rid in enumerate(rids) if rid == exc.row_id), None)
    if idx is None:
        return False
    prior_item = repository.read_message_row(exc.row_id)
    if not isinstance(prior_item, dict):
        return False
    dirty_item = rows[idx]
    if not isinstance(dirty_item, dict):
        return False
    prior_content = message_content(prior_item)
    fingerprint = canonical(message_content(dirty_item))
    committed_fp = canonical(prior_content)
    stamp = now()
    existing = _isolated_conflicts.get(exc.row_id)
    is_new = existing is None or existing.get("fingerprint") != fingerprint
    _isolated_conflicts[exc.row_id] = {
        "rowKey": exc.row_id,
        "messageId": exc.message_id or str(dirty_item.get("id") or exc.row_id),
        "thread": exc.thread_id or str(dirty_item.get("thread") or prior_item.get("thread") or ""),
        "fields": list(exc.fields),
        "error": str(exc)[:400],
        "since": existing["since"] if existing else stamp,
        "at": stamp,
        "count": (int(existing["count"]) + 1) if existing else 1,
        "fingerprint": fingerprint,
        "committedFingerprint": committed_fp,
        "content": prior_content,
    }
    sanitized = {**prior_content, **{k: v for k, v in dirty_item.items() if k in MESSAGE_VIEW_FIELDS}}
    new_rows = list(rows)
    new_rows[idx] = sanitized
    snap["messages"] = SnapshotRows(new_rows)
    if is_new:
        entry = _isolated_conflicts[exc.row_id]
        print(f"snapshot conflict isolated ({entry['thread'] or '?'} / {entry['messageId']}): {exc}", flush=True)
        log_decision({
            "thread": entry["thread"] or "ORCH",
            "decision": "save-fault",
            "source": "rule",
            "kind": "finished_message_conflict",
            "messageId": entry["messageId"],
            "fields": entry["fields"],
            "reason": str(exc),
        })
    return True


def save_fault_view() -> dict[str, Any]:
    """Snapshot of any active board.db writer/conflict fault for status endpoints, or {}."""
    with lock:
        return copy.deepcopy(save_fault) if save_fault else {}


_flush_repository: ContextVar[BoardStore | None] = ContextVar("flush_repository", default=None)


# The writer's hinted snapshots (only the named threads' rows compared) are checked by a full comparison at least this
# often, so a change made without naming its thread reaches board.db within this many seconds even on a quiet board.
FULL_SNAPSHOT_S = 10.0
_last_full_snapshot = [0.0]


def flush(*, cache=True, isolate_conflicts=False, hinted=False):
    """Write the state to board.db. hinted (the background writer): compare only the rows of the threads saves named
    since the last commit, unless a save named none or the last full comparison is FULL_SNAPSHOT_S old."""
    global _save_generation, _checkpoint_threads
    with lock:
        _dirty.clear()
        cut, hint = _pending_hint()
        mono = time.monotonic()
        if not hinted or hint is None or mono - _last_full_snapshot[0] >= FULL_SNAPSHOT_S:
            hint = None
            _last_full_snapshot[0] = mono
        snap = _snapshot(state, _committed, hint)
        jdir = _journal()
        entries = [p for p in jdir.iterdir() if p.suffix == ".json"] if jdir.is_dir() else []
        _save_generation += 1
        generation = _save_generation
    sync_fault = False
    clear_transient = False
    isolated_snap: list[dict[str, Any]] = []
    placed = False
    try:
        with _disk:
            if generation < _save_generation:
                return
            repository = board_store()
            path = repository.path if isinstance(repository, SqliteBoardStore) else None
            if path != _database:
                _isolated_conflicts.clear()
            if isolate_conflicts:
                prior_rows = _committed.get("messages", []) if path == _database else []
                _apply_isolated_conflicts(snap, prior_rows if isinstance(prior_rows, list) else [])
            token = _flush_repository.set(repository)
            try:
                for _attempt in range(MAX_CONFLICT_ISOLATIONS + 1):
                    try:
                        placed = _write_snapshot(snap) if cache else _write_snapshot(snap, cache=False)
                        clear_transient = True
                        break
                    except FinishedMessageConflict as exc:
                        if (isolate_conflicts and _attempt < MAX_CONFLICT_ISOLATIONS
                                and isinstance(repository, SqliteBoardStore)
                                and _isolate_conflict(repository, snap, exc)):
                            continue
                        raise
            finally:
                _flush_repository.reset(token)
                sync_fault = True
                isolated_snap = _isolated_snapshot()
            if placed:
                _committed_through(cut)
                _checkpoint_threads = set(snap["threads"])
                for entry_path in entries:
                    entry_path.unlink(missing_ok=True)
    finally:
        if sync_fault:
            _sync_save_fault(clear_transient=clear_transient, isolated=isolated_snap)
    _after_place(placed, generation)


def _write_snapshot(snap, cache=True, repository=None):
    global _committed, _database
    del cache  # board.db owns persistence; state.json is legacy migration input / explicit export only.
    repository = repository or _flush_repository.get() or board_store()
    path = repository.path if isinstance(repository, SqliteBoardStore) else None
    if path != _database:
        backup = config.STATE_FILE.with_name("state.pre-sqlite.json")
        if not backup.exists():
            has_snapshot = (
                repository.has_snapshot()
                if isinstance(repository, SqliteBoardStore)
                else (repository.read_state() is not None)
            )
            if not has_snapshot:
                # Preserve the complete recovered state before the first DB transaction.
                backup_tmp = backup.with_suffix(".tmp")
                with backup_tmp.open("w", encoding="utf-8") as f:
                    json.dump(snap, f)
                    f.flush()
                    os.fsync(f.fileno())
                backup_tmp.replace(backup)
    # Compare against the actual commit under _disk, even when another
    # generation finished while this snapshot was being taken.
    prior_snap = _committed if path == _database else None
    prior_messages = prior_snap.get("messages") if prior_snap is not None else None
    if isinstance(repository, SqliteBoardStore):
        repository.write_changes(snap, prior_snap, _writer_id)
    else:
        repository.write_state(snap)
    _committed, _database = snap, path
    _record_committed_finished(snap, prior_messages)
    if _commit_hooks and isinstance(repository, SqliteBoardStore):
        for hook in tuple(_commit_hooks):
            hook(repository, snap, prior_snap)
    if os.environ.get("BOARD_STORE_SHADOW") == "1":
        verify_parity(repository, snap)
    return True


_commit_hooks: list[Any] = []


def register_commit_hook(hook: Any) -> None:
    if hook not in _commit_hooks:
        _commit_hooks.append(hook)


def unregister_commit_hook(hook: Any) -> None:
    try:
        _commit_hooks.remove(hook)
    except ValueError:
        pass


# A burst of saves (a bulk action, several runs at once) shares one write: the writer waits this long after the first
# save marked the state dirty, instead of taking store.lock for a snapshot after every single save. stop_writer() and
# flush() write at once.
WRITER_COALESCE_S = 0.05


def _writer():
    backoff = 0.0
    while not _writer_stop.is_set() and _dirty.wait():
        if _writer_stop.is_set() or _writer_stop.wait(WRITER_COALESCE_S):
            break
        try:
            flush(cache=False, isolate_conflicts=True, hinted=True)
            backoff = 0.0
        except Exception as exc:
            backoff = WRITER_BACKOFF_BASE if backoff <= 0 else min(WRITER_BACKOFF_MAX, backoff * 2)
            _record_writer_fault(exc, backoff)
            print(f"snapshot failed (retry in {backoff:.1f}s):", exc, flush=True)
            _dirty.set()
            _writer_stop.wait(backoff)


def _shutdown_flush():
    flush(cache=True, isolate_conflicts=True)


def start_writer():
    global background
    background = True
    _writer_stop.clear()
    threading.Thread(target=_writer, daemon=True, name="state-writer").start()
    atexit.register(_shutdown_flush)


def stop_writer() -> None:
    """Stop deferred timers and flush the final SQLite + compatibility cache before exit/restart."""
    global background
    with _soon_lock:
        soon = _soon[0]
        _soon[0] = None
    if soon is not None:
        soon.cancel()
    with lock:
        retry = _retry[0]
        _retry[0] = None
    if retry is not None:
        retry.cancel()
    _writer_stop.set()
    _dirty.set()
    flush(cache=True, isolate_conflicts=True)
    background = False


# Windows: replacing state.json fails while another program has it open without sharing delete (a virus scanner or
# the indexer for a moment; on 13 Dec an agent's grep over it, for 50 minutes). A save that can't replace it keeps the
# state beside it (state.pending.json, which load() prefers when newer), keeps trying, and after SAVE_WARN_S says so:
# a line in the page's header, the orchestrator's notes and the decisions log, naming the program that holds it.
SAVE_WARN_S = 30.0
SAVE_RETRY_S = 5.0
save_trouble: dict[str, Any] = {}      # while saves can't replace state.json: since, fails, holder, told
_retry: list[threading.Timer | None] = [None]


def _place(tmp: pathlib.Path) -> bool:
    """tmp becomes state.json; False when Windows refuses. Retried briefly, under the lock, only while saves work:
    once a save failed, one try each (every retry held the lock for 0.75 s, and the board crawled)."""
    tries = 1 if save_trouble else 6
    for i in range(tries):
        try:
            tmp.replace(config.STATE_FILE)
            return True
        except PermissionError:
            if i < tries - 1:
                time.sleep(0.05 * (i + 1))
    try:
        tmp.replace(pending_file())          # the newest complete copy, where a restart finds it (load)
    except OSError:
        pass                                 # held too: state.tmp is complete and load() reads it
    return False


def holders(path: pathlib.Path) -> str:
    """The programs that have path open, as "grep.exe (pid 44576)" (Windows Restart Manager), or ''."""
    if sys.platform != "win32":
        return ""
    import ctypes
    from ctypes import wintypes

    class Unique(ctypes.Structure):
        _fields_ = [("pid", wintypes.DWORD), ("start", wintypes.FILETIME)]

    class Info(ctypes.Structure):
        _fields_ = [("proc", Unique), ("app", ctypes.c_wchar * 256), ("service", ctypes.c_wchar * 64),
                    ("type", ctypes.c_int), ("status", wintypes.DWORD), ("session", wintypes.DWORD),
                    ("restartable", wintypes.BOOL)]
    try:
        rm = ctypes.WinDLL("rstrtmgr")
        session, key = wintypes.DWORD(), ctypes.create_unicode_buffer(64)
        if rm.RmStartSession(ctypes.byref(session), 0, key):
            return ""
        try:
            files = (ctypes.c_wchar_p * 1)(str(path))
            if rm.RmRegisterResources(session, 1, files, 0, None, 0, None):
                return ""
            need, n, reasons = wintypes.UINT(0), wintypes.UINT(8), wintypes.DWORD()
            infos = (Info * 8)()
            if rm.RmGetList(session, ctypes.byref(need), ctypes.byref(n), infos, ctypes.byref(reasons)):
                return ""
            return ", ".join(f"{infos[i].app or 'a program'} (pid {infos[i].proc.pid})" for i in range(n.value))
        finally:
            rm.RmEndSession(session)
    except (OSError, AttributeError):
        return ""


def has_save_problem() -> bool:
    """Fast check for GET /api/health without acquiring store.lock."""
    with _fault_lock:
        return bool((save_trouble and save_trouble.get("told")) or save_fault)


def save_problem() -> str:
    """The line the page's header and the orchestrator's notes show while saves fail, or ''."""
    with _fault_lock:
        tr = save_trouble.copy()
        fault = copy.deepcopy(save_fault) if save_fault else {}
    parts: list[str] = []
    if tr and tr.get("told"):
        held = f" {tr['holder']} holds it open." if tr.get("holder") else " Another program holds it open."
        parts.append(f"state.json not saved since {tr['since']}:{held} The board keeps everything in memory and in "
                     f"{pending_file().name}, and keeps trying; stop that program to end it.")
    if fault:
        if fault.get("kind") == "finished_message_conflict":
            n = len(fault.get("isolated") or []) or 1
            parts.append(f"board.db isolated {n} conflicting finished message(s) since {fault['since']} "
                         f"({fault.get('thread') or '?'} / {fault.get('messageId') or '?'}): {fault.get('error')}. "
                         "Healthy threads continue saving.")
        else:
            parts.append(f"board.db save failed since {fault['since']} ({fault.get('kind')}): {fault.get('error')}")
    return " ".join(parts)


def _after_place(placed: bool, generation: int) -> None:
    with lock:
        # A newer placement owns both the recovery file and the retry state.
        if generation != _save_generation:
            return
        if placed:
            if save_trouble:
                with _fault_lock:
                    was = dict(save_trouble)
                    save_trouble.clear()
                pending_file().unlink(missing_ok=True)
                print(f"state.json saved again (not since {was['since']}, {was['fails']} saves)", flush=True)
                log_decision({"thread": "ORCH", "decision": "state-saved-again", "source": "rule",
                              "reason": f"state.json could be replaced again after {was['fails']} failed saves since {was['since']}"})
            return
        with _fault_lock:
            first = not save_trouble
            if first:
                save_trouble.update(since=now(), since_s=time.time(), fails=0, holder="", told=False)
            save_trouble["fails"] += 1
        if first:
            print("state.json is held by another program: this save went to state.pending.json; trying again", flush=True)
        if not save_trouble["told"] and time.time() - save_trouble["since_s"] >= SAVE_WARN_S:
            holder = holders(config.STATE_FILE)
            with _fault_lock:
                save_trouble["holder"] = holder
                save_trouble["told"] = True
            prob = save_problem()
            print(prob, flush=True)
            log_decision({"thread": "ORCH", "decision": "state-not-saved", "source": "rule", "holder": holder,
                          "reason": prob})
        if _retry[0] is None:                    # keep trying even when nothing else changes
            timer = threading.Timer(SAVE_RETRY_S, _retry_save)
            timer.daemon = True
            _retry[0] = timer
            timer.start()


def _retry_save() -> None:
    with lock:
        _retry[0] = None
        retry = bool(save_trouble)
    if retry:
        save_and_push()


# A run's live text changes at every step of every running agent. Saved one by one, with 25 runs at work and a 12 MB
# state, that was 8 saves a second, each holding the lock for its 0.1-1 s dump: the lock never came free and every page
# request waited behind it (13 Dec: the board took minutes to answer after a restart, when every re-attached run read
# its whole log again, one save per line). Such changes wait up to SAVE_SOON_S and go out in one save.
SAVE_SOON_S = 1.0
_soon_lock = threading.Lock()
_soon: list[threading.Timer | None] = [None]
_soon_tids: list[set[str] | None] = [set()]


def _save_soon_now() -> None:
    with _soon_lock:
        _soon[0] = None
        raw_tids = _soon_tids[0]
        _soon_tids[0] = set()
    tids = frozenset(raw_tids) if raw_tids else None
    # The timer coalesces display-only changes. Concurrent ordinary saves still invalidate stats.
    token = _live_only.set(True)
    tids_token = _live_tids.set(tids)
    try:
        save_and_push()
    finally:
        _live_tids.reset(tids_token)
        _live_only.reset(token)


def save_soon(tid: str | None = None) -> None:
    """Save and push within SAVE_SOON_S: every call meanwhile shares the one save. For changes only the page shows
    (a run's live text); anything a restart must keep goes through save_and_push."""
    with _soon_lock:
        if tid is None:
            _soon_tids[0] = None
        elif _soon_tids[0] is not None:
            _soon_tids[0].add(tid)
        if _soon[0] is None:
            timer = threading.Timer(SAVE_SOON_S, _save_soon_now)
            timer.daemon = True
            _soon[0] = timer
            timer.start()


# every decision the board or the engine makes, one JSON line each. The current file is decisions.jsonl; at the turn of
# the month it is renamed decisions-YYYY-MM.jsonl (the month its lines are from) and a new one starts. What the board
# reads on every decision (brakes, rests, the engine's prompt) comes from a per-thread index in memory, never from the
# file: it was read whole, 3.7 MB, on every call.
DECISIONS_LOG = config.DATA / "decisions.jsonl"
DECISION_POINTS_KEEP = 200  # decisionPoints kept per thread in state, the db and the API (older ones live on in lifecycle_events)
INDEX_KEEP = 400            # entries kept per thread in memory (the most any caller asks for)
# A done (or gone) thread keeps only its last DONE_INDEX_KEEP entries in memory: a big board's log holds hundreds of
# thousands of entries of finished threads (tens of MB of parsed dicts). Asked for more (it was reopened, a dedup looks
# further back), its entries are read again from the log, once.
DONE_INDEX_KEEP = 20
_trimmed: set[str] = set()
_dec_lock = threading.Lock()
_index: dict[str, collections.deque[dict[str, Any]]] = {}
_index_for: list[pathlib.Path | None] = [None]   # the file the index was built from: a test pointing elsewhere rebuilds it
_month: list[str] = [""]
_size: list[int] = [0]       # the size the file had after the board's own last write or read: a different one means it was changed


_UTC = datetime.UTC


def ts(s: str | None) -> int:
    """Seconds since the epoch for the board's UTC stamps (0 if unreadable)."""
    if not isinstance(s, str) or not s:
        return 0
    if (len(s) == 20 and s[4] == "-" and s[7] == "-" and s[10] == "T"
            and s[13] == ":" and s[16] == ":" and s[19] == "Z"):
        try:
            return int(datetime.datetime(
                int(s[0:4]), int(s[5:7]), int(s[8:10]),
                int(s[11:13]), int(s[14:16]), int(s[17:19]),
                tzinfo=_UTC,
            ).timestamp())
        except ValueError:
            return 0
    try:
        return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0


def log_files(folder: pathlib.Path | None = None) -> list[pathlib.Path]:
    """Every decision log file in the data folder, the rotated months and the current one, oldest first."""
    folder = folder or DECISIONS_LOG.parent
    current = folder / DECISIONS_LOG.name
    return [*sorted(folder.glob("decisions-????-??.jsonl")), *([current] if current.exists() else [])]


def _month_of(stamp: str) -> str:
    return stamp[:7] if re.match(r"\d{4}-\d\d", stamp or "") else ""


def _first_month(path: pathlib.Path) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    return _month_of(str(json.loads(line).get("at") or ""))
                except (ValueError, AttributeError):
                    continue
    except OSError:
        pass
    return ""


def rotate_log(now_month: str | None = None) -> pathlib.Path | None:
    """The turn of the month: the current file, when its lines are from an earlier month, becomes decisions-YYYY-MM.jsonl
    (added to the file of that month when there is one already). The index keeps its entries: the brakes look back
    across the turn. Returns the rotated file. Under _dec_lock."""
    now_month = now_month or now()[:7]
    if not DECISIONS_LOG.exists():
        return None
    old = _first_month(DECISIONS_LOG)
    if not old or old >= now_month:
        return None
    target = DECISIONS_LOG.with_name(f"decisions-{old}.jsonl")
    try:
        if target.exists():
            with open(target, "ab") as out, open(DECISIONS_LOG, "rb") as src:
                out.write(src.read())
            DECISIONS_LOG.unlink()
        else:
            DECISIONS_LOG.replace(target)
    except OSError as e:
        print("could not rotate the decisions log:", e, flush=True)     # tried again at the next entry
        return None
    return target


def _load_index() -> None:
    """Build the per-thread index from the current file and the month before it (the brakes look back across the turn
    of a month): the last INDEX_KEEP entries of every thread. Under _dec_lock."""
    _index.clear()
    _index_for[0] = DECISIONS_LOG
    rotate_log()
    _size[0] = _file_size()
    _month[0] = now()[:7]
    for path in log_files()[-2:]:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            tid = d.get("thread") if isinstance(d, dict) else None
            if isinstance(tid, str):
                _index.setdefault(tid, collections.deque(maxlen=INDEX_KEEP)).append(d)
    _trim_inactive()


def _trim_inactive() -> None:
    """Keep only the last DONE_INDEX_KEEP entries of threads that are done or no longer on the board. Under _dec_lock."""
    _trimmed.clear()
    raw = state.get("threads") if isinstance(state, dict) else None
    try:
        statuses = {tid: (t.get("status") if isinstance(t, dict) else None)
                    for tid, t in list(raw.items())} if isinstance(raw, dict) else {}
    except RuntimeError:          # the state changed size while read without the lock: keep everything this time
        return
    for tid, dq in _index.items():
        if tid == "ORCH" or (tid in statuses and statuses[tid] != "done"):
            continue
        if len(dq) > DONE_INDEX_KEEP:
            _index[tid] = collections.deque(list(dq)[-DONE_INDEX_KEEP:], maxlen=INDEX_KEEP)
            _trimmed.add(tid)


def _reload_thread(tid: str) -> None:
    """A trimmed thread's last INDEX_KEEP entries, read again from the log files the index is built from. Under
    _dec_lock."""
    _trimmed.discard(tid)
    needle = json.dumps(tid)
    dq: collections.deque[dict[str, Any]] = collections.deque(maxlen=INDEX_KEEP)
    for path in log_files()[-2:]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if needle not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict) and d.get("thread") == tid:
                        dq.append(d)
        except OSError:
            continue
    if dq:
        _index[tid] = dq


def decisions_since(tid: str, cut_s: float) -> list[dict[str, Any]]:
    """Every logged entry of the thread stamped at or after cut_s, oldest first, read from the log files themselves
    (the current month and the one before), not from the index: the index keeps only the last INDEX_KEEP entries, and
    a window that needs more (the per-hour brake of a busy thread) would be cut short. Takes no lock: callers must not
    hold store.lock for this file read."""
    needle = json.dumps(tid)
    out: list[dict[str, Any]] = []
    for path in log_files()[-2:]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if needle not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict) and d.get("thread") == tid and ts(d.get("at")) >= cut_s:
                        out.append(d)
        except OSError:
            continue
    return out


def _file_size() -> int:
    try:
        return DECISIONS_LOG.stat().st_size
    except OSError:
        return 0


def _ready() -> None:
    """The index is there and matches the file. A file somebody else changed (deleted, cut, edited by hand) is read
    again; checking costs one stat call. Under _dec_lock."""
    if _index_for[0] != DECISIONS_LOG or _file_size() != _size[0]:
        _load_index()


def invalidate_decision(t: dict[str, Any]) -> None:
    """Invalidate outstanding engine and child requests, even after release/reopen. Under lock."""
    t["decisionRevision"] = t.get("decisionRevision", 0) + 1


def last_user_message(tid: str | None, msgs: list[dict[str, Any]]) -> dict[str, Any]:
    """When timestamps tie, the last appended user message begins the current turn."""
    return max((m for m in reversed(msgs) if m.get("thread") == tid and m.get("state") != "deleted"
                and m.get("principal") == "user"),
               key=lambda m: m.get("at") or "", default={})


def log_decision(entry: dict[str, Any]) -> None:
    entry["at"] = now()
    if "gen" not in entry:
        try:
            from . import generations
            gen = generations.current()
            if gen:
                entry["gen"] = gen
        except Exception as exc:
            logging.getLogger(__name__).debug("generation stamp skipped: %s", type(exc).__name__)
    if exp := os.environ.get("BOARD_EXP_ID"):
        entry.setdefault("exp", exp)
    if arm := os.environ.get("BOARD_EXP_ARM"):
        entry.setdefault("arm", arm)
    thread = entry.get("thread")
    from .status import lifecycle_decision_source
    point_source = lifecycle_decision_source(entry)
    if point_source:
        entry.setdefault("pointId", entry.get("id") or uuid.uuid4().hex)
    if entry.get("decision") in ("continue", "approve", "answer", "review", "ask-user", "complete", "park", "pause", "spawn"):
        with lock:
            entry["userMessageId"] = last_user_message(thread, state["messages"]).get("id")
            if entry["decision"] not in ("approve", "answer"):
                from . import retries
                t = state["threads"].get(thread, {})
                t.pop("decisionRests", None)
                for scope in ("engine", "stuck", "redecide"):
                    retries.reset(t, scope)
    with _dec_lock:
        _ready()
        if entry["at"][:7] != _month[0]:
            rotate_log(entry["at"][:7])
            _month[0] = entry["at"][:7]
        with open(DECISIONS_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        _size[0] = _file_size()
        tid = entry.get("thread")
        if isinstance(tid, str):
            _index.setdefault(tid, collections.deque(maxlen=INDEX_KEEP)).append(entry)
    if point_source:
        with lock:
            target = state["threads"].get(thread)
            if target:
                points = target.setdefault("decisionPoints", {})
                points[entry["pointId"]] = {
                    "at": entry["at"], "source": point_source, "decision": entry["decision"],
                    "episodeId": target.get("episodeId") or thread,
                    **{key: entry[key] for key in ("requestedAt", "decidedAt", "appliedAt", "messageId") if entry.get(key) is not None},
                }
                # A rolling window: the lifecycle_events rows written when a point first appears keep the full record.
                while len(points) > DECISION_POINTS_KEEP:
                    del points[next(iter(points))]
                if background:
                    _note_dirty(frozenset((str(thread),)))
                    _dirty.set()


_once_lock = threading.Lock()


def log_decision_once(entry: dict[str, Any], key: str, *, quiet_s: float | None = None) -> bool:
    """Log a decision unless the thread's last decision of the same kind was made from the same inputs: `key` names them
    (the question being kept, the PRs and heads a sweep acted on). The entry carries the key, so a changed state has a
    new key and is logged and decided again. quiet_s: also log an unchanged one again after that many seconds (None:
    never). True when the entry was written. (22 Dec: ask-kept 399 times, watchdog-pr-recovery 249 and agent-refused
    219, each one the same answer to the same state.)"""
    entry["key"] = key
    with _once_lock:
        with _dec_lock:
            _ready()
            tid = str(entry.get("thread"))
            kept = _index.get(tid) or ()
            last = next((d for d in reversed(kept) if d.get("decision") == entry.get("decision")), None)
            if last is None and tid in _trimmed:
                _reload_thread(tid)
                kept = _index.get(tid) or ()
                last = next((d for d in reversed(kept) if d.get("decision") == entry.get("decision")), None)
        if last and last.get("key") == key and (quiet_s is None or time.time() - ts(last.get("at")) < quiet_s):
            return False
        log_decision(entry)
    return True


def recent_decisions(tid: str, n: int = 5, since_s: float | None = None) -> list[dict[str, Any]]:
    """The thread's last n logged decisions (at most INDEX_KEEP), oldest first, optionally only the last since_s seconds.
    From memory: the file is read once, at the first call."""
    with _dec_lock:
        _ready()
        if tid in _trimmed and n > len(_index.get(tid) or ()):
            _reload_thread(tid)
        out = list(_index.get(tid) or ())
    if since_s is not None:
        cut = time.time() - since_s
        out = [d for d in out if ts(d.get("at")) >= cut]
    return out[-n:] if n > 0 else []


for _note in _START_NOTES:          # the runs adopted or stopped at start (_orphan_runs), now that the log can be written
    log_decision(_note)
