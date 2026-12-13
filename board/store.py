"""The shared state: state.json loaded once at import (with its start-up clean-ups), the lock around it, saving it
and pushing it to the page (server-sent events), and the decisions log. Every module changes store.state in place."""
import calendar
import collections
import json
import pathlib
import queue
import re
import threading
import time
from typing import Any
from . import actors, config, orders, payload as page_payload, peers

lock = threading.RLock()
listeners: list[queue.Queue[str]] = page_payload.feed.listeners   # the open pages' queues (board/payload.py)
procs: dict[str, Any] = {}   # thread id -> Popen


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load() -> dict[str, Any]:
    if config.STATE_FILE.exists():
        return json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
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
REATTACH = []
for tid, t in state["threads"].items():   # re-attach to agents still running from before a restart
    if t.get("run") == "running":
        m = next((m for m in state["messages"] if m["thread"] == tid and m["state"] == "running"), None)
        if t.get("pid") and t.get("log") and m and not (t.get("pidStarted") and peers.started(t["pid"]) != t["pidStarted"]):
            REATTACH.append((tid, m, t["pid"], t["log"]))
        else:
            t["run"] = "idle"
            if m:                                # its process ended while no board was there to read it: the board
                m.update(state="stopped", live="", answeredAt=now(),     # goes on with it at start (app.continue_cut_off)
                         answer="the run ended while the board was down.")
                t["cutOff"] = m["id"]
_live = {r[0] for r in REATTACH}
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


def save_and_push():
    with lock:
        clear_expired_snoozes()
        keep_orch_buttons()
        drop_old_live()
        settle_actors()
        # serialized once, compact: the same text goes to disk and to every open page. Before, it was written twice
        # (once indented) under this lock on every change, and at 9.7 MB every click on the page waited for it (11 Dec)
        payload = json.dumps(state)
        tmp = config.STATE_FILE.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        # Windows: replacing fails while another process (a virus scanner, the indexer, a reader) has state.json open
        # for a moment. Retry briefly instead of failing the caller; the next save writes everything anyway.
        for i in range(6):
            try:
                tmp.replace(config.STATE_FILE)
                break
            except PermissionError:
                if i == 5:
                    print("state.json is locked by another program; saved next time", flush=True)
                time.sleep(0.05 * (i + 1))
        page_payload.feed.publish(state)       # to the open pages: only what changed of what they show (board/payload.py)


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
