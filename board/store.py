"""The shared state: state.json loaded once at import (with its start-up clean-ups), the lock around it, saving it
and pushing it to the page (server-sent events), and the decisions log. Every module changes store.state in place."""
import calendar
import copy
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
for _t in state["threads"].values():      # a decision that was being made when the board stopped: back to the user
    if _t.pop("deciding", None):
        _t["needs"] = _t.get("asked") or "the board restarted while the engine was deciding: pick the next step"
for _rid, _r in state["threads"].items():  # a thread whose review thread is still open waits for it: not "needs you"
    _p = state["threads"].get(_r.get("reviewOf") or "")
    if _r.get("kind") == "review" and not _r.get("reviewDone") and _rid in _live and _p:
        _p["waitingReview"] = _rid
        if re.match(r"(?i)^\s*(nothing|none|no decision|-|$)", _p.get("needs") or "") or _p.get("status") == "working":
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


def needs_live(m: dict) -> bool:
    """Whether the page still shows a message's running log (`live`): while its run goes, and while its answer waits
    for a summary (sumWait in board.js; the page itself stops waiting after 4 minutes)."""
    return m.get("state") == "running" or (m.get("state") == "answered" and m.get("summary") is None
                                           and not m.get("summaryError"))


def page_item(key: str, x: Any) -> Any:
    """An entry of state[key] as the page gets it. A finished message's `live` (up to 4000 characters each, 3.7 MB of
    the 8.7 MB state on 11 Dec) stays in state.json but is not sent: the page never shows it."""
    if key == "messages" and isinstance(x, dict) and "live" in x and not needs_live(x):
        return {k: v for k, v in x.items() if k != "live"}
    return x


def page_state() -> dict[str, Any]:
    """The whole state as the page gets it (see page_item). Call with the lock held."""
    return {k: [page_item(k, x) for x in v] if isinstance(v, list) else v for k, v in state.items()}


# The page gets the whole state once, when it connects (/api/events), and then only what changed: each push is
# {"lists": {key: {"set": [entries], "ids": [order]}}, "dicts": {key: {"set": {id: value}, "del": [ids]}},
#  "whole": {key: value}, "drop": [keys]}, every part left out when nothing in it changed. "set" holds entries that
# are new or changed (new ones in state order, after the others); "ids" comes only when entries went away or moved.
# 11 Dec: every save sent the whole 8.7 MB state to every tab, every 0.3-2 s while the orchestrator ran.
ID_LISTS = ("messages", "permissions")    # lists of objects with a unique "id"
ID_DICTS = ("threads",)                   # objects keyed by id
_SCALAR = (str, int, float, bool, type(None))


def _snap(x: Any) -> Any:
    """What an entry is now, kept to compare with later: its fields, nested values copied (entries are changed in
    place). Comparing `tuple(x.items())` with it runs at C speed; strings that did not change are the same objects.
    A value that changes only between equal numbers (1, 1.0, True) is not seen until something else in it changes."""
    if isinstance(x, dict):
        return tuple((k, v if isinstance(v, _SCALAR) else copy.deepcopy(v)) for k, v in x.items())
    return copy.deepcopy(x)


def _now(x: Any) -> Any:
    return tuple(x.items()) if isinstance(x, dict) else x


class _Part:
    """One list or dict of the state as last saved: per id its snapshot, its JSON for state.json (as "id": {...} for
    a dict) and its JSON for the page; and the order of the ids."""

    def __init__(self) -> None:
        self.snap: dict[str, Any] = {}
        self.file: dict[str, str] = {}
        self.page: dict[str, str] = {}
        self.ids: list[str] = []


class _Mirror:
    """What the last save wrote and pushed. Only entries that changed are serialized again. Used under the lock."""

    def __init__(self) -> None:
        self.parts: dict[str, _Part] = {}
        self.whole: dict[str, str] = {}           # other keys: their JSON for the page at the last push
        self.seq = 0

    @staticmethod
    def _entries(key: str, value: Any) -> list[tuple[str, Any]] | None:
        """(id, entry) of a list or dict the page gets in parts; None when it can't be (no unique string ids)."""
        if key in ID_DICTS and isinstance(value, dict):
            return list(value.items())
        if key in ID_LISTS and isinstance(value, list) and all(isinstance(x, dict) and isinstance(x.get("id"), str)
                                                               for x in value):
            ids = [x["id"] for x in value]
            if len(set(ids)) == len(ids):
                return list(zip(ids, value, strict=True))
        return None

    def update(self, st: dict[str, Any]) -> tuple[list[Any], str]:
        """state.json's text in pieces (file_text joins them, after the lock, into exactly json.dumps(st)) and the push
        for the page, from the entries kept since the last save and those that changed since."""
        file_parts: list[Any] = []
        diff: dict[str, dict[str, str]] = {"lists": {}, "dicts": {}, "whole": {}}
        for key, value in st.items():
            entries = self._entries(key, value)
            if entries is None:
                text = json.dumps(value)
                file_parts.append(f"{json.dumps(key)}: {text}")
                if key in ID_LISTS and isinstance(value, list):
                    text = json.dumps([page_item(key, x) for x in value])
                if self.whole.get(key) != text:
                    diff["whole"][key] = text
                self.parts.pop(key, None)
                self.whole[key] = text
                continue
            self.whole.pop(key, None)
            is_dict = key in ID_DICTS
            part = self.parts.get(key)
            first = part is None
            if part is None:
                part = self.parts[key] = _Part()
            changed: list[tuple[str, str]] = []
            ids = [i for i, _ in entries]
            for i, x in entries:
                if part.snap.get(i, part) != _now(x):          # (part: no snapshot yet)
                    part.snap[i] = _snap(x)
                    part.file[i] = f"{json.dumps(i)}: {json.dumps(x)}" if is_dict else json.dumps(x)
                    page = json.dumps(page_item(key, x))
                    if part.page.get(i) != page:
                        changed.append((i, page))
                    part.page[i] = page
            prev = part.ids
            gone = [i for i in prev if i not in value] if is_dict else []
            if len(part.snap) > len(ids):
                keep = set(ids)
                for i in [i for i in part.snap if i not in keep]:
                    del part.snap[i], part.file[i], part.page[i]
            part.ids = ids
            if is_dict:
                file_parts.append((f"{json.dumps(key)}: {{", [part.file[i] for i in ids], "}"))
                if changed or gone or first:
                    bits = [f'"set": {{{", ".join(f"{json.dumps(i)}: {p}" for i, p in changed)}}}']
                    if gone:
                        bits.append(f'"del": {json.dumps(gone)}')
                    diff["dicts"][key] = "{" + ", ".join(bits) + "}"
            else:
                file_parts.append((f"{json.dumps(key)}: [", [part.file[i] for i in ids], "]"))
                moved = first or ids[:len(prev)] != prev        # anything but entries added at the end
                if changed or moved:
                    bits = [f'"set": [{", ".join(p for _, p in changed)}]']
                    if moved:
                        bits.append(f'"ids": {json.dumps(ids)}')
                    diff["lists"][key] = "{" + ", ".join(bits) + "}"
        drop = sorted(k for k in set(self.parts) | set(self.whole) if k not in st)
        for key in drop:
            self.parts.pop(key, None)
            self.whole.pop(key, None)
        out = [f'"{name}": {{{", ".join(f"{json.dumps(k)}: {v}" for k, v in part.items())}}}'
               for name, part in diff.items() if part]
        if drop:
            out.append(f'"drop": {json.dumps(drop)}')
        self.seq += 1
        return file_parts, "{" + ", ".join(out) + "}"


def file_text(parts: list[Any]) -> str:
    """The pieces from _Mirror.update as one text: the big join runs outside the lock (its strings never change)."""
    return "{" + ", ".join(p if isinstance(p, str) else p[0] + ", ".join(p[1]) + p[2] for p in parts) + "}"


_mirror = _Mirror()
_file_lock = threading.Lock()
_written = 0           # the save whose text state.json holds


def full_push() -> str:
    """The first push to a page that connects: the whole state as the page gets it. Call with the lock held."""
    return json.dumps({"full": page_state()})


def save_and_push():
    with lock:
        clear_expired_snoozes()
        keep_orch_buttons()
        parts, payload = _mirror.update(state)
        seq = _mirror.seq
        for q in list(listeners):          # in order, under the lock: each push builds on the one before
            q.put(payload)
    # the file is written outside the lock (unless the caller holds it): a reader of the state no longer waits for
    # the disk.
    _write(seq, file_text(parts))


def _write(seq: int, text: str) -> None:
    """state.json gets the text of save number seq. Saves can reach this out of order: one older than what state.json
    already holds writes nothing."""
    global _written
    with _file_lock:
        if seq < _written:
            return
        tmp = config.STATE_FILE.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        # Windows: replacing fails while another process (a virus scanner, the indexer, a reader) has state.json open
        # for a moment. Retry briefly instead of failing the caller; the next save writes everything anyway.
        for i in range(6):
            try:
                tmp.replace(config.STATE_FILE)
                _written = seq
                break
            except PermissionError:
                if i == 5:
                    print("state.json is locked by another program; saved next time", flush=True)
                time.sleep(0.05 * (i + 1))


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
