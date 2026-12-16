"""The shared state: SQLite loaded once at import (with its start-up clean-ups), the lock around it, saving it
and pushing it to the page (server-sent events), and the decisions log. Every module changes store.state in place."""
import atexit
import copy
import calendar
import collections
from contextvars import ContextVar
import json
import os
import pathlib
import queue
import re
import sys
import threading
import time
import uuid
from typing import Any
from . import config, orders, payload as page_payload, peers, quiet
from .db import BoardStore, SnapshotRows, SqliteBoardStore, message_finished, verify_parity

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
_last_entry = 0


def record_send(msg, before, thread):
    """One durable file per admission. Keep just the thread changes needed to replay it."""
    global _last_entry
    folder = _journal()
    folder.mkdir(exist_ok=True)
    _last_entry = max(time.time_ns(), _last_entry + 1)
    path = folder / f"{_last_entry:020}-{msg['id']}.json"
    tmp = path.with_suffix(".tmp")
    data = {"message": msg, "set": {k: v for k, v in thread.items() if k not in before or v != before[k]},
            "remove": list(before.keys() - thread.keys())}
    if msg["thread"] not in _checkpoint_threads:
        # A newly created thread may itself still be waiting for its first snapshot.
        data["newThread"] = thread
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def _recover(got):
    seen = {m.get("id") for m in got["messages"] if isinstance(m, dict)}
    for path in sorted(_journal().glob("*.json")):
        entry = json.loads(path.read_text(encoding="utf-8"))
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
    return got


def board_store() -> BoardStore:
    """Select the persistence backend once; callers depend only on BoardStore."""
    return SqliteBoardStore(config.STATE_FILE.with_name("board.db"))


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
        msg["auto"] = True  # a continuation is not another message or approval from the user
        if carry_authority:
            previous["retried"] = msg["id"]  # old failures must not offer a second automatic retry
        state["messages"].insert(index, previous)
        if carry_authority:
            from . import grants
            grants.continue_message(state["threads"][msg["thread"]], previous["id"], msg["id"])


def load() -> dict[str, Any]:
    """The newest complete copy of the state: state.json, or the copy a save left beside it while state.json was held
    open by another program (13 Dec: a grep held state.json for 50 minutes, every save since lived only in memory).
    A copy that doesn't parse (cut off mid-write) is passed over."""
    saved = board_store().read_state()
    if saved is not None:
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
    _eng = _t.get("engine") if _t.get("engine") in ("codex", "pi", "antigravity") else "claude"
    if _t.get("runnerEngine", "codex") != _eng:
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


REATTACH = []
_known = {t["pid"] for t in state["threads"].values() if isinstance(t.get("pid"), int) and t.get("run") == "running"}
for tid, t in state["threads"].items():   # re-attach to agents still running from before a restart
    if t.get("run") == "running":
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
            if m:                                # its process ended while no board was there to read it: the board
                m.update(state="stopped", live="", answeredAt=now(),     # goes on with it at start (app.continue_cut_off)
                         answer=CUT_OFF_ANSWER)
                t["cutOff"] = m["id"]
_live = {r[0] for r in REATTACH}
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


def keep_orch_buttons():
    """The orchestrator relays questions from many threads, one answer each; the thread's buttons belong to its latest
    answer. Save them on that answer, so an earlier question keeps its own buttons after a newer answer came (4 Dec).
    Only while the orchestrator rests: during a run or a decision the buttons may still be the previous answer's."""
    t = state["threads"].get("ORCH")
    if not t or not t.get("options") or t.get("run") == "running" or t.get("deciding"):
        return
    for m in reversed(state["messages"]):
        if m.get("thread") == "ORCH" and m.get("answer") and m.get("state") != "deleted":
            if m.get("summary") and m.get("options") != t["options"]:
                m["options"] = [dict(o) for o in t["options"]]
            return


LIVE_KEEP_S = 300      # a finished run's live text is shown only while its summary is written (the page: 4 min)


def drop_old_live() -> None:
    """A run's live text (up to 4000 characters) only matters while it runs and while its summary is written; kept on
    every message it made up 4 MB of the state the page receives on every change (11 Dec). Called under the lock."""
    now = time.time()
    for m in state["messages"]:
        if m.get("live") and m.get("state") not in ("running", "steering", "queued", "intake") \
                and now - ts(m.get("answeredAt") or m.get("at")) > LIVE_KEEP_S:
            m.pop("live", None)


_save_generation = 0
_live_only = ContextVar("live_only", default=False)


@quiet.doing("save", "board.db")
def save_and_push():
    if CANARY:
        return
    with lock:
        expired = clear_expired_snoozes()
        if not _live_only.get() or expired:
            from . import cycle
            cycle.transition(state)
        keep_orch_buttons()
        drop_old_live()
        # Retire unsafe global grants inherited from an older board on the next save.
        allowed = state.get("alwaysAllowed")
        if isinstance(allowed, dict) and isinstance(allowed.get("classes"), dict):
            from . import grants
            for name in grants.NO_ALWAYS:
                allowed["classes"].pop(name, None)
        page_payload.feed.publish(state, live_only=_live_only.get() and not expired)
    persist()


# The server coalesces saves. Startup, offline tools and final shutdown save synchronously.
background = False
_dirty = threading.Event()
_disk = threading.Lock()


def persist():
    if background:
        _dirty.set()
    else:
        flush(cache=False)


CACHE_INTERVAL = 60.0
_cache_at = 0.0
_writer_id = uuid.uuid4().hex
_committed: dict[str, Any] = {}
_database: pathlib.Path | None = None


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
            if k not in old or (v is not old[k] and not _same(v, old[k])):
                return False
        return True
    if isinstance(value, list):
        return len(value) == len(old) and all(_same(a, b) for a, b in zip(value, old, strict=True))
    return value == old


def _snapshot(current, previous):
    """Callers mutate plain nested dicts through retained aliases. Compare in
    memory under lock, copying only dirty rows. Published snapshots are immutable."""
    def freeze(row, old):
        return old if _same(row, old) else copy.deepcopy(row)

    snap: dict[str, Any] = {}
    for key, value in current.items():
        if key == "threads":
            prior = previous.get(key, {})
            snap[key] = {tid: freeze(t, prior.get(tid)) for tid, t in value.items()}
        elif key in ("messages", "permissions"):
            rows = previous.get(key, [])
            dirty = [i for i, m in enumerate(value) if i >= len(rows) or not _same(m, rows[i])]
            if not dirty and len(rows) == len(value) and isinstance(rows, SnapshotRows):
                snap[key] = rows
            else:
                updated = SnapshotRows(rows[:len(value)], rows, dirty)
                for i in dirty:
                    updated[i:i + 1] = [copy.deepcopy(value[i])]
                snap[key] = updated
        else:
            snap[key] = freeze(value, previous.get(key))
    return snap


def flush(*, cache=True):
    global _save_generation, _checkpoint_threads
    with lock:
        _dirty.clear()
        snap = _snapshot(state, _committed)
        entries = list(_journal().glob("*.json"))
        _save_generation += 1
        generation = _save_generation
    with _disk:
        if generation < _save_generation:
            return
        placed = _write_snapshot(snap) if cache else _write_snapshot(snap, cache=False)
        if placed:
            _checkpoint_threads = set(snap["threads"])
            for path in entries:
                path.unlink(missing_ok=True)
    _after_place(placed, generation)


def _write_snapshot(snap, cache=True):
    global _committed, _database, _cache_at
    repository = board_store()
    backup = config.STATE_FILE.with_name("state.pre-sqlite.json")
    if not backup.exists() and repository.read_state() is None:
        # Preserve the complete recovered state before the first DB transaction.
        backup_tmp = backup.with_suffix(".tmp")
        with backup_tmp.open("w", encoding="utf-8") as f:
            json.dump(snap, f)
            f.flush()
            os.fsync(f.fileno())
        backup_tmp.replace(backup)
    # Compare against the actual commit under _disk, even when another
    # generation finished while this snapshot was being taken.
    path = repository.path if isinstance(repository, SqliteBoardStore) else None
    if isinstance(repository, SqliteBoardStore):
        repository.write_changes(snap, _committed if path == _database else None, _writer_id)
    else:
        repository.write_state(snap)
    _committed, _database = snap, path
    if os.environ.get("BOARD_STORE_SHADOW") == "1":
        verify_parity(repository, snap)
    if not cache and not save_trouble and config.STATE_FILE.exists() and time.monotonic() - _cache_at < CACHE_INTERVAL:
        return True
    # The database commits first and is authoritative on restart, including when
    # replacing the compatibility cache fails or the process dies before placement.
    snap = {k: v for k, v in snap.items() if k != "messages"}
    snap["boardStore"] = "sqlite-v1"
    tmp = config.STATE_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(json.dumps(snap))
        f.flush()
        os.fsync(f.fileno())
    placed = _place(tmp)
    if placed:
        _cache_at = time.monotonic()
    return placed


def _writer():
    while _dirty.wait():
        try:
            flush(cache=False)
        except Exception as exc:
            print("snapshot failed:", exc, flush=True)
            _dirty.set()
            time.sleep(1)


def start_writer():
    global background
    background = True
    threading.Thread(target=_writer, daemon=True, name="state-writer").start()
    atexit.register(flush)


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


def save_problem() -> str:
    """The line the page's header and the orchestrator's notes show while saves fail, or ''."""
    with lock:
        tr = save_trouble.copy()
    if not tr or not tr.get("told"):
        return ""
    held = f" {tr['holder']} holds it open." if tr.get("holder") else " Another program holds it open."
    return (f"state.json not saved since {tr['since']}:{held} The board keeps everything in memory and in "
            f"{pending_file().name}, and keeps trying; stop that program to end it.")


def _after_place(placed: bool, generation: int) -> None:
    with lock:
        # A newer placement owns both the recovery file and the retry state.
        if generation != _save_generation:
            return
        if placed:
            if save_trouble:
                was = dict(save_trouble)
                save_trouble.clear()
                pending_file().unlink(missing_ok=True)
                print(f"state.json saved again (not since {was['since']}, {was['fails']} saves)", flush=True)
                log_decision({"thread": "ORCH", "decision": "state-saved-again", "source": "rule",
                              "reason": f"state.json could be replaced again after {was['fails']} failed saves since {was['since']}"})
            return
        first = not save_trouble
        if first:
            save_trouble.update(since=now(), since_s=time.time(), fails=0, holder="", told=False)
        save_trouble["fails"] += 1
        if first:
            print("state.json is held by another program: this save went to state.pending.json; trying again", flush=True)
        if not save_trouble["told"] and time.time() - save_trouble["since_s"] >= SAVE_WARN_S:
            save_trouble["holder"] = holders(config.STATE_FILE)
            save_trouble["told"] = True
            print(save_problem(), flush=True)
            log_decision({"thread": "ORCH", "decision": "state-not-saved", "source": "rule", "holder": save_trouble["holder"],
                          "reason": save_problem()})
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


def _save_soon_now() -> None:
    with _soon_lock:
        _soon[0] = None
    # The timer coalesces display-only changes. Concurrent ordinary saves still invalidate stats.
    token = _live_only.set(True)
    try:
        save_and_push()
    finally:
        _live_only.reset(token)


def save_soon() -> None:
    """Save and push within SAVE_SOON_S: every call meanwhile shares the one save. For changes only the page shows
    (a run's live text); anything a restart must keep goes through save_and_push."""
    with _soon_lock:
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
INDEX_KEEP = 400            # entries kept per thread in memory (the most any caller asks for)
_dec_lock = threading.Lock()
_index: dict[str, collections.deque[dict[str, Any]]] = {}
_index_for: list[pathlib.Path | None] = [None]   # the file the index was built from: a test pointing elsewhere rebuilds it
_month: list[str] = [""]
_size: list[int] = [0]       # the size the file had after the board's own last write or read: a different one means it was changed


def ts(s: str | None) -> int:
    """Seconds since the epoch for the board's UTC stamps (0 if unreadable)."""
    try:
        return calendar.timegm(time.strptime(s or "", "%Y-%m-%dT%H:%M:%SZ"))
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
                and not (m.get("by_orch") or m.get("auto") or m.get("from_agent"))),
               key=lambda m: m.get("at") or "", default={})


def log_decision(entry: dict[str, Any]) -> None:
    entry["at"] = now()
    thread = entry.get("thread")
    if entry.get("decision") in ("continue", "approve", "answer", "review", "ask-user", "complete", "park", "pause", "spawn"):
        with lock:
            entry["userMessageId"] = last_user_message(thread, state["messages"]).get("id")
            if entry["decision"] not in ("approve", "answer"):
                state["threads"].get(thread, {}).pop("decisionRests", None)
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


def recent_decisions(tid: str, n: int = 5, since_s: float | None = None) -> list[dict[str, Any]]:
    """The thread's last n logged decisions (at most INDEX_KEEP), oldest first, optionally only the last since_s seconds.
    From memory: the file is read once, at the first call."""
    with _dec_lock:
        _ready()
        out = list(_index.get(tid) or ())
    if since_s is not None:
        cut = time.time() - since_s
        out = [d for d in out if ts(d.get("at")) >= cut]
    return out[-n:] if n > 0 else []
