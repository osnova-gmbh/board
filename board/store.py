"""The shared state: state.json loaded once at import (with its start-up clean-ups), the lock around it, saving it
and pushing it to the page (server-sent events), and the decisions log. Every module changes store.state in place."""
import calendar
import json
import queue
import re
import threading
import time
from typing import Any
from . import config, peers

lock = threading.RLock()
listeners: list[queue.Queue[str]] = []          # queues for server-sent events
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
    _eng = _t.get("engine") if _t.get("engine") in ("codex", "pi") else "claude"
    if _t.get("runnerEngine", "codex") != _eng:
        _t["runner"] = False
        _t.pop("steerDir", None)
for _m in state["messages"]:              # messages "steered" into a run that is gone wait in the queue again
    if _m.get("state") == "steering" and (state["threads"].get(_m["thread"]) or {}).get("run") != "running":
        _m["state"] = "queued"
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
def redecide_cut_off(st: dict[str, Any]) -> list[str]:
    """At startup: a decision that was being made when the board stopped is made again. Nobody's question: the board
    decides the answer again by itself, at once (limits.resume_due); the thread counts as working meanwhile. Only an
    answer it cannot pick up again goes back as it stood. Returns the threads it set to be decided again."""
    again = []
    for tid, t in st["threads"].items():
        if not t.pop("deciding", None):
            continue
        mine = [m for m in st["messages"] if m["thread"] == tid and m.get("state") != "deleted"]
        last = mine[-1] if mine else None
        t["needs"] = t.get("asked") or ""
        if tid != "ORCH" and last and last.get("state") == "answered" and last.get("answer") and not last.get("review"):
            t["limit"] = {"until": now(), "when": "", "msg": last.get("id"), "what": "decision", "at": now(),
                          "rest": "restart", "why": "the board restarted while the orchestrator was deciding"}
            again.append(tid)
    return again


redecide_cut_off(state)
for _t in state["threads"].values():
    if str(_t.get("needs") or "").startswith("the run broke off: the board continues it"):
        # its retry timer lived in the stopped board: nothing continues it now, so don't say something will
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
        if m.get("live") and m.get("state") not in ("running", "steering", "queued") \
                and now - ts(m.get("answeredAt") or m.get("at")) > LIVE_KEEP_S:
            m.pop("live", None)


def save_and_push():
    with lock:
        clear_expired_snoozes()
        keep_orch_buttons()
        drop_old_live()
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
        for q in list(listeners):
            q.put(payload)


# every decision the board or the engine makes, one JSON line each
DECISIONS_LOG = config.DATA / "decisions.jsonl"


def ts(s: str | None) -> int:
    """Seconds since the epoch for the board's UTC stamps (0 if unreadable)."""
    try:
        return calendar.timegm(time.strptime(s or "", "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0


def log_decision(entry: dict[str, Any]) -> None:
    entry["at"] = now()
    with open(DECISIONS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def recent_decisions(tid: str, n: int = 5, since_s: float | None = None) -> list[dict[str, Any]]:
    out = []
    if DECISIONS_LOG.exists():
        for line in DECISIONS_LOG.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("thread") == tid:
                out.append(d)
    if since_s is not None:
        cut = time.time() - since_s
        out = [d for d in out if ts(d.get("at")) >= cut]
    return out[-n:]
