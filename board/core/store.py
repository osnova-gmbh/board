"""The shared state: state.json loaded once at import (with its start-up clean-ups), the lock around it, saving it
and pushing it to the page (server-sent events), and the decisions log. Every module changes store.state in place."""
import atexit
import calendar
import collections
import json
import os
import pathlib
import queue
import re
import sys
import threading
import time
from typing import Any
from . import actors, config, subscriptions

lock = threading.RLock()
listeners: list[queue.Queue[str]] = subscriptions.listeners   # the open pages' queues (board/payload.py)
procs: dict[str, Any] = {}   # thread id -> Popen


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def pending_file() -> pathlib.Path:
    """Where a save goes while state.json can't be replaced (another program holds it open): see save_and_push."""
    return config.STATE_FILE.with_name("state.pending.json")


def archive_dir() -> pathlib.Path:
    """Where the messages of finished threads are kept on disk (see _encode): one file per thread, beside state.json."""
    return config.STATE_FILE.with_name("archive-messages")


ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,80}\.\d{1,20}\.json$")
_archived: dict[str, tuple[str, str, tuple[str, ...] | None]] = {}   # thread id -> (archive file, its text, its entries)


def _is_stub(m: Any) -> bool:
    return isinstance(m, dict) and "archive" in m and "thread" not in m


def _resolve(got: dict[str, Any]) -> dict[str, tuple[str, str, tuple[str, ...] | None]] | None:
    """A loaded state's archived messages put back in their places: state.json names, for each message of a finished
    thread, the archive file and the place in it ({"archive": name, "n": k}). The archive files found, by thread; None
    when one is missing or doesn't parse (that copy of the state is then passed over)."""
    msgs = got.get("messages")
    if not isinstance(msgs, list) or not any(_is_stub(m) for m in msgs):
        return {}
    files: dict[str, tuple[list[Any], str]] = {}
    out = []
    for m in msgs:
        if not _is_stub(m):
            out.append(m)
            continue
        name, n = m.get("archive"), m.get("n")
        if not isinstance(name, str) or not ARCHIVE_NAME.match(name) or not isinstance(n, int):
            return None
        if name not in files:
            try:
                text = (archive_dir() / name).read_text(encoding="utf-8")
                files[name] = (json.loads(text), text)
            except (OSError, ValueError):
                return None
        lst = files[name][0]
        if not isinstance(lst, list) or not 0 <= n < len(lst) or not isinstance(lst[n], dict):
            return None
        out.append(lst[n])
    got["messages"] = out
    seen: dict[str, tuple[str, str, tuple[str, ...] | None]] = {}
    for name, (lst, text) in files.items():
        tid = next((str(x.get("thread")) for x in lst if isinstance(x, dict)), "")
        if tid:
            seen[tid] = (name, text, None)
    return seen


def load() -> dict[str, Any]:
    """The newest complete copy of the state: state.json, or the copy a save left beside it while state.json was held
    open by another program (13 Dec: a grep held state.json for 50 minutes, every save since lived only in memory).
    A copy that doesn't parse (cut off mid-write), or names an archive file that is not there, is passed over."""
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
            seen = _resolve(got)
            if seen is None:
                print(f"state: {f.name} names an archive file that is missing or broken: passed over", flush=True)
                continue
            if f != config.STATE_FILE:
                print(f"state: loaded {f.name}, newer than state.json (a save could not replace it)", flush=True)
            _archived.clear()
            _archived.update(seen)
            return got
    if config.STATE_FILE.exists():           # nothing parses: fail loudly rather than start empty over the user's state
        got = json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
        if _resolve(got) is None:
            raise SystemExit("state.json names archive files (data/archive-messages) that are missing or broken")
        return got
    return {"threads": {}, "messages": [], "permissions": []}


state = load()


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
    if config.is_unc(t.get("cwd")) and t.get("driver") == "board":
        t["driver"], t["driverNote"] = "", "its folder is a network path: the board doesn't run agents there"


def migrate_effort_defaults(saved: dict[str, Any]) -> None:
    # "high" was stored on every thread at creation, so the Settings page's effort never applied (T497): a work
    # thread's or the orchestrator's stored "high" is dropped once, and the setting (high unless changed) applies
    if saved.get("effortDefaultsMigrated"):
        return
    for _t in saved.get("threads", {}).values():
        if _t.get("effort") == "high" and _t.get("kind") != "review":
            _t.pop("effort", None)
    saved["effortDefaultsMigrated"] = True


for _t in state["threads"].values():
    check_settings(_t)
migrate_effort_defaults(state)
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


def _restore_steered() -> None:
    from .. import orders
    for _m in state["messages"]:              # messages "steered" into a run that is gone: given to the agent, or still waiting
        _t = state["threads"].get(_m["thread"]) or {}
        if _m.get("state") == "steering" and _t.get("run") != "running":
            if steer_taken(_t, _m.get("id")):
                _m.update(state="steered", steeredAt=_m.get("steeredAt") or now(), noReply=True)   # the agent has it: never sent again
            else:
                # an answer of the thread names its order id: the agent had read it, so it is not delivered a second time
                _m["state"] = "answered" if orders.answered_in(state["messages"], _m) else "queued"


_restore_steered()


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


def _process_started(pid: int) -> int | None:
    from .. import peers
    return peers.started(pid)


def gone(t: dict[str, Any]) -> bool:
    """The run's process is surely gone: its number now belongs to another process (it started at another time), or
    no process has it. Anything the system can't say counts as still there (13 Dec: a run set idle on an unsure check
    was continued as cut off, a second run beside the live one). A run whose start time was never saved and whose
    process is gone is not "gone" here: it is re-attached and its log read to its end, as before."""
    pid, was = t.get("pid"), t.get("pidStarted")
    if not was or not isinstance(pid, int):
        return False
    now_started = _process_started(pid)
    if now_started is not None:
        return now_started != was
    return _alive(pid) is False


def reattachable(tid: str, t: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The running message of a run that a starting board re-attaches to (a process id, its log, a running message,
    and the same process as when it started); None when it can't be. The one test for this: the load below uses it,
    and so does runs.restart_notes, which says before a restart what comes back after it."""
    if t.get("run") != "running":
        return None
    m = next((m for m in messages if m.get("thread") == tid and m.get("state") == "running"), None)
    if t.get("pid") and t.get("log") and m and not gone(t):
        return m
    return None


CUT_OFF_ANSWER = "the run ended while the board was down."
REATTACH = []
_known = {t["pid"] for t in state["threads"].values() if isinstance(t.get("pid"), int) and t.get("run") == "running"}
for tid, t in state["threads"].items():   # re-attach to agents still running from before a restart
    if t.get("run") == "running":
        m = next((m for m in state["messages"] if m["thread"] == tid and m["state"] == "running"), None)
        if m and not t.get("pid"):
            # its start was under way when the board stopped: its process id was never saved. A process of it that
            # runs is found by its mark (board/adopt.py) and re-attached; never continued beside it as cut off
            from .. import adopt
            got = adopt.find_run(tid, skip=_known)
            if got:
                t["pid"], t["log"], t["runId"] = got
                t["pidStarted"] = _process_started(got[0])
                _known.add(got[0])
        m = reattachable(tid, t, state["messages"])
        if m:
            REATTACH.append((tid, m, t["pid"], t["log"]))
        else:
            m = next((m for m in state["messages"] if m["thread"] == tid and m["state"] == "running"), None)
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


def settle_actors() -> None:
    """Every change the page shows says who made it (board/actors.py). Records written with the older fields only (a
    hold's or a wait's "by", a card's "by", a last decision's "source") get the actor they stand for; the ones that
    name theirs keep it. Under the lock."""
    for t in state["threads"].values():
        for key, field in (("lastDecision", "source"), ("hold", "by"), ("waitFor", "by"), ("startWhen", "by"),
                           ("discardedBy", "by")):
            r = t.get(key)
            if isinstance(r, dict) and r.get("actor") not in actors.ALL:
                r["actor"] = actors.of_source(r.get(field))
        for r in (t.get("gateAccepted") or {}).values():
            if isinstance(r, dict) and r.get("actor") not in actors.ALL:
                r["actor"] = actors.of_source(r.get("by"))
    for c in state.get("permissions") or []:
        if c.get("decidedBy") not in actors.ALL and c.get("state") in ("allowed", "denied", "unanswered", "expired"):
            c["decidedBy"] = actors.of_card(c)


SYNC_SAVE = True        # state.json is written before save_and_push returns; the running board turns it off (app.main)
_dirty = threading.Event()
_write_lock = threading.Lock()                          # one write of state.json at a time
_writer: list[threading.Thread | None] = [None]
_start_lock = threading.Lock()
CHUNK = 64                                              # entries serialized between two looks at the other threads
# 14 Dec: with runs at work the state (14.7 MB) was written every 1-1.5 s, and every request waited 0.5-1 s (3-4 s in
# the browser) before each write landed: each save built the page's whole update under the lock and dumped the whole
# state. Now a write comes at most every SAVE_GAP seconds and only when what it writes changed, each entry is dumped
# again only when it changed, a run's live text stays out of the file, and the messages of finished threads live in
# archive files that are written once (see _encode). A crash between two writes loses at most SAVE_GAP seconds.
SAVE_GAP = 3.0
NOT_SAVED = ("live",)       # a message's fields a restart rebuilds (a re-attached run reads its log again): not written
ACTIVE_MSG = ("queued", "running", "steering", "pending", "intake", "held")
_texts: dict[tuple[str, str], tuple[dict[str, Any], str]] = {}    # entry -> (its copy at the last write, its JSON)
_last: dict[str, Any] = {"text": "", "at": 0.0}        # what the last write wrote, and when (time.monotonic)


def _dump_chunked(obj: Any) -> str:
    """json.dumps of one value, a few entries at a time: the C encoder keeps the interpreter for as long as one call
    lasts (0.25-0.5 s for the whole 12 MB state), and every request waited for it. A list or dict is dumped entry by
    entry, with a pause after each CHUNK of them where other threads run."""
    parts: list[str] = []
    if isinstance(obj, list):
        for i in range(0, len(obj), CHUNK):
            parts.extend(json.dumps(x) for x in obj[i:i + CHUNK])
            time.sleep(0)
        return "[" + ", ".join(parts) + "]"
    if isinstance(obj, dict):
        for i, (k, v) in enumerate(obj.items()):
            parts.append(json.dumps(k) + ": " + json.dumps(v))
            if i % CHUNK == CHUNK - 1:
                time.sleep(0)
        return "{" + ", ".join(parts) + "}"
    return json.dumps(obj)


def snapshot() -> dict[str, Any]:
    """The state copied under the lock, each thread, message and permission one level deep (a few ms for 500 threads
    and 5000 entries): what is read from the copy afterwards, outside the lock, is not changed under the reader's feet.
    Values inside an entry (a list of buttons) are shared; each json.dumps of one value runs in one piece."""
    with lock:
        out: dict[str, Any] = {}
        for k, v in state.items():
            if k in ("messages", "permissions") and isinstance(v, list):
                out[k] = [dict(x) if isinstance(x, dict) else x for x in v]
            elif k == "threads" and isinstance(v, dict):
                out[k] = {tid: dict(t) if isinstance(t, dict) else t for tid, t in v.items()}
            else:
                out[k] = list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v
        return out


_snapshot = snapshot        # the old name


def _text(kind: str, key: str, c: dict[str, Any], new: dict[tuple[str, str], Any]) -> str:
    """One entry's JSON (a message or a permission), dumped again only when it changed: the copy is compared with the
    copy the last write took. The cached JSON value is independent of the live entry, so nested edits count too."""
    hit = _texts.get((kind, key))
    txt = hit[1] if hit and hit[0] == c else json.dumps(c)
    new[(kind, key)] = hit if hit and hit[0] == c else (json.loads(txt), txt)
    return txt


def _keyed(kind: str, items: list[Any], new: dict[tuple[str, str], Any]) -> list[str]:
    """The JSON of each entry of a list (messages, permissions), in order."""
    out: list[str] = []
    seen: dict[str, int] = {}
    for x in items:
        if isinstance(x, dict):
            key = str(x.get("id"))
            n = seen[key] = seen.get(key, -1) + 1
            out.append(_text(kind, f"{key}#{n}", x, new))
        else:
            out.append(json.dumps(x))
    return out


def archived(t: Any, msgs: list[dict[str, Any]]) -> bool:
    """A thread whose messages go to its archive file: it is done and nothing of it waits or runs."""
    return (isinstance(t, dict) and t.get("status") == "done" and t.get("run") != "running"
            and not any(m.get("state") in ACTIVE_MSG for m in msgs))


def _encode(snap: dict[str, Any]) -> tuple[str, list[tuple[str, str, str]], dict[str, tuple[str, str, tuple[str, ...] | None]]]:
    """The text of state.json for a snapshot, the archive files to write first ([(thread, file name, text)]) and the
    archive as it will be ({thread: (file name, text)}). A finished thread's messages are written to its own archive
    file, once, under a new name each time they change, and state.json keeps one small entry per message in its place
    ({"archive": name, "n": k}), so the order of all messages stays as it is. Messages never leave memory: the board
    reads them in many places."""
    new: dict[tuple[str, str], Any] = {}
    msgs = [x for x in snap.get("messages") or []]
    for m in msgs:
        if isinstance(m, dict):
            for k in NOT_SAVED:
                m.pop(k, None)              # the snapshot's own copy
    texts = _keyed("m", msgs, new)
    by: dict[str, list[int]] = {}
    for i, m in enumerate(msgs):
        if isinstance(m, dict):
            by.setdefault(str(m.get("thread")), []).append(i)
    threads = snap.get("threads") or {}
    writes: list[tuple[str, str, str]] = []
    arch: dict[str, tuple[str, str, tuple[str, ...] | None]] = {}
    stubs: dict[int, str] = {}
    for tid, idx in by.items():
        if not archived(threads.get(tid), [msgs[i] for i in idx]):
            continue
        parts = tuple(texts[i] for i in idx)
        had = _archived.get(tid)
        if had and had[2] is not None and had[2] == parts:     # the same entries (the same strings): the same file
            name, body = had[0], had[1]
        else:
            body = "[" + ", ".join(parts) + "]"
            if had and had[1] == body:
                name = had[0]
            else:
                safe = re.sub(r"[^A-Za-z0-9_-]", "_", tid)[:60] or "thread"
                name = f"{safe}.{time.time_ns()}.json"
                writes.append((tid, name, body))
        arch[tid] = (name, body, parts)
        for n, i in enumerate(idx):
            stubs[i] = f'{{"archive": "{name}", "n": {n}}}'       # the name has no character JSON escapes
    top = []
    for k, v in snap.items():
        if k == "messages" and isinstance(v, list):
            part = "[" + ", ".join(stubs.get(i, t) for i, t in enumerate(texts)) + "]"
        elif k == "permissions" and isinstance(v, list):
            part = "[" + ", ".join(_keyed("p", v, new)) + "]"
        elif k == "threads" and isinstance(v, dict):
            part = _dump_chunked(v)         # a thread's lists and dicts do change in place: dumped whole
        else:
            part = _dump_chunked(v)
        top.append(json.dumps(k) + ": " + part)
    _texts.clear()
    _texts.update(new)
    return "{" + ", ".join(top) + "}", writes, arch


def write_state(snap: dict[str, Any] | None = None) -> None:
    """state.json from the state as it is now (or the given snapshot): the archive files that changed first, each under
    a new name, then state.json to a temporary file, put in place (_place: a program holding state.json open makes the
    save wait beside it, see there). A crash at any point leaves a complete state.json (or its pending copy) whose
    archive files are all there; files no state names any more are removed once state.json is in place. Nothing is
    written when nothing written changed."""
    from .. import quiet
    with _write_lock:
        _dirty.clear()                  # a change from here on makes the next write; this one may or may not have it
        snap = snap if snap is not None else snapshot()
        text, writes, arch = _encode(snap)
        same = text == _last["text"] and not writes and _last.get("file") == config.STATE_FILE
        if same and not save_trouble and config.STATE_FILE.exists():
            _last["at"] = time.monotonic()
            return
        if writes:
            archive_dir().mkdir(parents=True, exist_ok=True)
        for _tid, name, body in writes:
            (archive_dir() / name).write_text(body, encoding="utf-8")
        _archived.clear()
        _archived.update(arch)
        tmp = config.STATE_FILE.with_suffix(".tmp")
        with quiet.doing("save", "state.json"):
            tmp.write_text(text, encoding="utf-8")
            placed = _place(tmp)
            _last.update(text=text, at=time.monotonic(), file=config.STATE_FILE)
            if placed:
                _drop_unnamed({v[0] for v in arch.values()})
    _after_place(placed)


def _drop_unnamed(named: set[str]) -> None:
    """Archive files the state.json just placed doesn't name: an older version of a thread's archive, or a thread that
    is open again. Only the board's own file names in its own folder."""
    try:
        files = list(archive_dir().iterdir())
    except OSError:
        return
    for f in files:
        if ARCHIVE_NAME.match(f.name) and f.name not in named:
            try:
                f.unlink()
            except OSError:
                pass


def _writer_loop() -> None:
    while True:
        _dirty.wait()
        wait = _last["at"] + SAVE_GAP - time.monotonic()
        if wait > 0:                     # changes meanwhile go out together, in one write
            time.sleep(wait)
        try:
            write_state()
        except Exception as e:           # never ends the writer: the next change writes again
            print("could not write state.json:", type(e).__name__, e, flush=True)
            time.sleep(1)


def persist() -> None:
    """state.json is to be written. Called by every change (save_and_push); the writer thread does it, at most every
    SAVE_GAP seconds, so a change never waits for the file, and changes made meanwhile make one write, not one each.
    The board writes it before it exits (flush)."""
    if SYNC_SAVE:
        write_state()
        return
    _dirty.set()
    if _writer[0] is None:
        with _start_lock:
            if _writer[0] is None:
                th = threading.Thread(target=_writer_loop, daemon=True, name="state-writer")
                th.start()
                _writer[0] = th


def flush() -> None:
    """Whatever is not written yet is written now, in this thread (before the board exits): a write in progress is
    waited for, then what changed since is written."""
    with _write_lock:
        pass
    if _dirty.is_set():
        write_state()


atexit.register(flush)


def housekeeping() -> None:
    """The clean-ups every save does first. Under the lock."""
    clear_expired_snoozes()
    keep_orch_buttons()
    from .. import orch
    orch.fill_answer_options()
    drop_old_live()


# The open pages' update was built under the lock at every save: page_state over 500 threads and the JSON of every
# thread and message they show, 0.2-0.6 s, and every request (each one looks at the lock) waited for it. The running
# board builds it in a thread of its own, from a snapshot, outside the lock, at most every PUSH_GAP seconds.
PUSH_GAP = 0.5
_push_due = threading.Event()
_pusher: list[threading.Thread | None] = [None]


def _pusher_loop() -> None:
    from .. import payload as page_payload
    last = 0.0
    while True:
        _push_due.wait()
        wait = last + PUSH_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _push_due.clear()                # a change from here on makes the next push; this one may or may not have it
        last = time.monotonic()
        try:
            with lock:
                housekeeping()           # here, not in the click's request (save_and_push)
            page_payload.feed.publish_from(lock, snapshot)
        except Exception as e:           # never ends the pusher: the next change pushes again
            print("could not push to the page:", type(e).__name__, e, flush=True)
            time.sleep(0.5)


def push_soon() -> None:
    """The open pages get what changed within PUSH_GAP seconds (the pusher thread)."""
    _push_due.set()
    if _pusher[0] is None:
        with _start_lock:
            if _pusher[0] is None:
                th = threading.Thread(target=_pusher_loop, daemon=True, name="page-pusher")
                th.start()
                _pusher[0] = th


def save_and_push():
    """The state changed: the open pages get what changed and state.json is written. On the running board both happen
    in the background (the pusher, after the housekeeping, and the writer), so the caller never waits for them."""
    if not SYNC_SAVE:
        push_soon()
        persist()
        return
    from .. import payload as page_payload
    with lock:
        housekeeping()
        settle_actors()
        page_payload.feed.publish(state)       # to the open pages: only what changed of what they show (board/payload.py)
    persist()


def save_thread(*tids: Any) -> None:
    """A click changed these threads (snooze, pin, a card's answer, stop, a queued message edited...): on the running
    board the open pages get those threads at once (push_now, a few ms), and everything else - the housekeeping, the
    update of the whole page, the file - follows in the background. The click is answered without waiting for any of it
    (14 Dec: a snooze waited for the whole page's update and the housekeeping under the lock)."""
    if not SYNC_SAVE:
        push_now({str(t) for t in tids if t})
    save_and_push()


def push_now(tids: set[str]) -> None:
    """A change in these threads only (a message sent to one): the open pages get it now, at the cost of those threads,
    not of the whole board; every other part of what they show waits for the next save_and_push. The file is written
    soon."""
    from .. import payload as page_payload
    with lock:
        page_payload.feed.publish(state, only=set(tids))
    persist()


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
    tr = save_trouble
    if not tr or not tr.get("told"):
        return ""
    held = f" {tr['holder']} holds it open." if tr.get("holder") else " Another program holds it open."
    return (f"state.json not saved since {tr['since']}:{held} The board keeps everything in memory and in "
            f"{pending_file().name}, and keeps trying; stop that program to end it.")


def _after_place(placed: bool) -> None:
    """Outside the lock: what a save that could, or could not, replace state.json leads to."""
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
    _retry[0] = None
    if save_trouble:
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
    save_and_push()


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


def log_decision(entry: dict[str, Any]) -> None:
    entry["at"] = now()
    actors.stamp(entry)                       # who made it (board/actors.py): the caller's, else read from its source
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
