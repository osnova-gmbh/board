"""A thread that waits to start (conditional dispatch). The orchestrator (or the user) makes a thread whose agent must
not run yet: it gets its T number, title, goal and first message now, and the board starts it, once, when every one
of its conditions holds. Its row says "waiting to start: <the conditions in plain words>"; it has "start now" and
"discard it" buttons.

  {"thread": "T05"}                         T05 is complete: the user accepted it as done
  {"thread": "T05", "is": "goal_reached"}   T05 reported its goal reached (or is done)
  {"pr": "owner/repo#12"}                   that GitHub pull request is merged (gh, at most every PR_EVERY seconds)
  {"at": "2026-12-12T09:00"}                that time has passed (no zone: this PC's local time)
  {"user_message": "T05"}                   the user sent a message in T05 (ORCH too) after the condition was set;
  {"user_message": "ORCH", "contains": "x"}   with "contains", only a message with those words counts

All must hold. A condition that can no longer happen (the PR was closed without a merge, the named thread was
discarded or is gone) makes the waiting thread blocked: its row says "blocked: <why>", the user and the orchestrator
are told once (a board event), and its start / discard buttons stay. A date can't become impossible. When the reason
goes away (the PR is reopened) it waits again. A condition that held once stays met (a merged PR, a thread accepted as done). The board looks every
round of its loop (orch.events_loop, every few seconds): dates, threads and messages cost nothing, PRs ask gh. A thread
on hold is not started; it starts when its conditions hold after the hold ends."""
import datetime
import re
import subprocess
import threading
import time
import uuid
from typing import Any
from . import events, holds, runs, store, textrules

PR_EVERY = 180                    # seconds between two gh checks of the same pull request
PR_TIMEOUT = 30                   # one gh call at most this long
PR_BACKGROUND = True              # gh runs on its own thread, so a slow gh never holds up the board's loop (tests: off)
_pr_busy = threading.Lock()
PR_RE = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")
TID_RE = re.compile(r"^(T\d+|ORCH)$")
START_LABEL, DISCARD_LABEL = "start now", "discard it"
START_TEXT, DISCARD_TEXT = "Board: start this waiting thread now.", "Board: discard this waiting thread."
OPTIONS = [{"label": START_LABEL, "text": START_TEXT, "rec": False},
           {"label": DISCARD_LABEL, "text": DISCARD_TEXT, "rec": False}]
MAX_CONDS = 10


def parse_at(s: str) -> str:
    """The UTC stamp of a date/time ('2026-12-12T09:00', '2026-12-12 09:00:00+01:00', '...Z', '2026-12-12'). A time
    without a zone is this PC's local time. ValueError when it can't be read."""
    s = str(s or "").strip()
    if not s:
        raise ValueError("empty")
    d = datetime.datetime.fromisoformat(s.replace("Z", "+00:00") if s.endswith("Z") else s)
    if d.tzinfo is None:
        d = d.astimezone()                       # naive: the local time of this PC
    return d.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def check(conds: Any, tid: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """The conditions as the board keeps them, or an error. Under the lock (it looks up threads)."""
    if isinstance(conds, dict):
        conds = [conds]
    if not isinstance(conds, list) or not conds:
        return [], "start_when must be a non-empty list of conditions"
    if len(conds) > MAX_CONDS:
        return [], f"start_when takes at most {MAX_CONDS} conditions"
    out = []
    for c in conds:
        if not isinstance(c, dict):
            return [], "each start_when condition is an object"
        keys = {k for k in ("thread", "pr", "at", "user_message") if c.get(k) not in (None, "")}
        if len(keys) != 1:
            return [], 'each condition names exactly one of "thread", "pr", "at", "user_message"'
        k = keys.pop()
        if k == "thread":
            ref = str(c["thread"]).strip().upper()
            is_ = str(c.get("is") or "done").strip().lower().replace(" ", "_")
            if is_ not in ("done", "goal_reached"):
                return [], 'a thread condition\'s "is" is "done" or "goal_reached"'
            if not re.match(r"^T\d+$", ref) or ref not in store.state["threads"] or ref == tid:
                return [], f"unknown thread in start_when: {c['thread']}"
            out.append({"thread": ref, "is": is_})
        elif k == "pr":
            m = PR_RE.match(str(c["pr"]).strip())
            if not m:
                return [], 'a pr condition is "owner/repo#number"'
            out.append({"pr": f"{m.group(1)}#{m.group(2)}"})
        elif k == "at":
            try:
                out.append({"at": parse_at(c["at"])})
            except (TypeError, ValueError, OSError, OverflowError):
                return [], 'an at condition is a date/time like "2026-12-12T09:00" (local) or with a zone'
        else:
            ref = str(c["user_message"]).strip().upper()
            if not TID_RE.match(ref) or ref not in store.state["threads"] or ref == tid:
                return [], f"unknown thread in start_when: {c['user_message']}"
            cond: dict[str, Any] = {"user_message": ref}
            words = " ".join(str(c.get("contains") or "").split())[:200]
            if words:
                cond["contains"] = words
            out.append(cond)
    return out, ""


def local(stamp: str) -> str:
    s = store.ts(stamp)
    return time.strftime("%d %b %Y, %H:%M", time.localtime(s)) if s else stamp


def words(c: dict[str, Any]) -> str:
    """One condition in plain words."""
    if "thread" in c:
        return f"{c['thread']} is done" if c.get("is") == "done" else f"{c['thread']} reports its goal reached"
    if "pr" in c:
        return f"PR {c['pr']} is merged"
    if "at" in c:
        return f"it is {local(c['at'])}"
    return f"you write in {c['user_message']}" + (f" with \"{c['contains']}\"" if c.get("contains") else "")


def impossible(c: dict[str, Any]) -> str:
    """Why an unmet condition can no longer happen, in plain words, or ''. Under the lock. PRs use the state gh last
    gave (c["prState"])."""
    if c.get("met"):
        return ""
    if "pr" in c:
        return f"PR {c['pr']} was closed without a merge" if c.get("prState") == "CLOSED" else ""
    ref = c.get("thread") or c.get("user_message")
    if not ref:
        return ""
    o = store.state["threads"].get(ref)
    if o is None:
        return f"{ref} no longer exists"
    if o.get("discarded"):
        return f"{ref} was discarded"
    return ""


def plain(sw: dict[str, Any]) -> str:
    """The row's line: what is still awaited (the met ones last, ticked)."""
    conds = sw.get("conds") or []
    open_ = [words(c) for c in conds if not c.get("met")]
    met = [words(c) + " ✓" for c in conds if c.get("met")]
    return " and ".join(open_ + met)


def put(t: dict[str, Any], conds: list[dict[str, Any]], by: str) -> None:
    """Set (or change) the thread's start condition. Under the lock."""
    t["startWhen"] = {"conds": conds, "by": by, "set": store.now()}
    t["startWhen"]["text"] = plain(t["startWhen"])
    t["status"], t["needs"], t["complete"] = "need", "", False
    t["options"] = [dict(o) for o in OPTIONS]
    t["updated"] = store.now()


def waiting(t: dict[str, Any] | None) -> dict[str, Any] | None:
    sw = (t or {}).get("startWhen")
    return sw if isinstance(sw, dict) else None


def first_message(tid: str) -> dict[str, Any] | None:
    return next((m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "pending"), None)


def pending_message(tid: str, text: str, flags: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"id": uuid.uuid4().hex[:10], "thread": tid, "text": text, "at": store.now(), "state": "pending", **(flags or {})}


def pr_state(pr: str) -> str | None:
    """The pull request's state as gh says it: MERGED, CLOSED (without a merge) or OPEN; None when gh can't tell
    (try again later)."""
    m = PR_RE.match(pr)
    if not m:
        return None
    try:
        r = subprocess.run(["gh", "pr", "view", m.group(2), "--repo", m.group(1), "--json", "state", "-q", ".state"],
                           capture_output=True, text=True, timeout=PR_TIMEOUT, encoding="utf-8", errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip().upper() or None


def _met_now(c: dict[str, Any], set_at: str, now_s: float) -> bool:
    """A condition that costs nothing to check. Under the lock."""
    if "thread" in c:
        o = store.state["threads"].get(c["thread"]) or {}
        # done: the user accepted it (the board's own check leaves "complete" set until then); a review or a probe
        # closes itself with "complete" set, and that counts as done
        done = o.get("status") == "done" and not o.get("discarded") and \
            (not o.get("complete") or o.get("kind") in ("review", "probe"))
        if c.get("is") == "goal_reached":
            return done or bool(o.get("claimsDone") or o.get("complete"))
        return done
    if "at" in c:
        return store.ts(c["at"]) <= now_s
    if "user_message" in c:
        want = (c.get("contains") or "").lower()
        return any(m["thread"] == c["user_message"] and m.get("state") not in ("deleted", "pending")
                   and (m.get("at") or "") >= set_at and holds.user_message(m)
                   and m.get("text") not in (START_TEXT, DISCARD_TEXT)
                   and (not want or want in (m.get("text") or "").lower())
                   for m in store.state["messages"])
    return False


def refusal(t: dict[str, Any] | None, source: str) -> str:
    """Why this thread can't be started now by source ("rule", "orchestrator", "user"), or ''. Under the lock."""
    sw = waiting(t)
    if not t or not sw:
        return "it doesn't wait to start (it has started, or was discarded)"
    if t.get("id") in store.procs or t.get("run") == "running":
        return "a run is going in it"
    h = holds.hold_of(t)
    if h and source != "user":
        return f"it is on hold ({h.get('why')}): only the user starts it now"
    if source == "rule" and not all(c.get("met") for c in sw.get("conds") or []):
        return "its conditions don't all hold (they were changed)"
    return ""


def start(tid: str, why: str, source: str) -> bool:
    """Start a waiting thread with its stored first message, once. False when it no longer waits, a run is going in
    it, it is on hold (only the user's start lifts that), or (for the board's own start) its conditions changed."""
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is None or refusal(t, source):
            return False
        sw = t.pop("startWhen")
        msg = first_message(tid)
        if source == "user" and holds.lift(t, "user"):
            holds.log(tid, "hold-lifted", None, "user")
        t["options"] = [o for o in t.get("options") or [] if o.get("label") not in (START_LABEL, DISCARD_LABEL)]
        t["needs"], t["updated"] = "", store.now()
        if msg:
            t["status"] = "working"
            msg["state"], msg["startedBecause"] = "queued", why
        else:                                        # its first message is gone: nothing to run, the user says what
            t["status"], t["needs"] = "need", "its stored first message is gone: write it its task"
        _drop_events(tid)
    store.log_decision({"thread": tid, "decision": "start-when-met", "source": source, "reason": why,
                        "conditions": sw.get("conds")})
    store.save_and_push()
    if msg:
        runs.start_run(tid, msg)
    return True


def _drop_events(tid: str) -> None:
    """Its "can't start" event is settled once it starts or goes. Under the lock."""
    box = events.events_box()
    box["pending"] = [e for e in box["pending"] if not (e["thread"] == tid and e["decision"] == "blocked")]


def discard(tid: str, source: str) -> bool:
    """A waiting thread goes to done without ever running. Under no lock."""
    with store.lock:
        t = store.state["threads"].get(tid)
        sw = waiting(t)
        if not t or not sw:
            return False
        t.pop("startWhen", None)
        msg = first_message(tid)
        if msg:
            msg["state"] = "deleted"
        t["options"], t["needs"] = [], ""
        t["status"], t["complete"], t["discarded"], t["updated"] = "done", False, True, store.now()
        _drop_events(tid)
    store.log_decision({"thread": tid, "decision": "start-when-discarded", "source": source,
                        "conditions": sw.get("conds")})
    store.save_and_push()
    return True


def due(now_s: float | None = None) -> list[str]:
    """Called every round of the board's loop: marks met conditions (PRs through gh, each at most every PR_EVERY
    seconds) and starts every waiting thread whose conditions all hold. Returns the threads it started."""
    now_s = time.time() if now_s is None else now_s
    asks: list[tuple[str, dict[str, Any]]] = []
    changed = False
    with store.lock:
        for tid, t in store.state["threads"].items():
            sw = waiting(t)
            if not sw:
                continue
            for c in sw.get("conds") or []:
                if c.get("met"):
                    continue
                if "pr" in c:
                    if now_s - float(c.get("checked") or 0) >= PR_EVERY:
                        c["checked"] = now_s                 # asked now: not again before PR_EVERY
                        asks.append((tid, c))
                elif _met_now(c, sw.get("set") or "", now_s):
                    c["met"] = store.now()
                    changed = True
    if asks and PR_BACKGROUND:                       # gh off the loop: what it finds counts from the next round
        if _pr_busy.acquire(blocking=False):
            threading.Thread(target=_ask_gh, args=(asks,), daemon=True).start()
        else:
            with store.lock:                         # the last batch is still going: ask these next round
                for _tid, c in asks:
                    c.pop("checked", None)
    elif asks:
        changed = _check_prs(asks) or changed
    started: list[str] = []
    blocked: list[tuple[str, str]] = []
    with store.lock:
        ready = []
        for tid, t in store.state["threads"].items():
            sw = waiting(t)
            if not sw:
                continue
            why = "; ".join(w for w in (impossible(c) for c in sw.get("conds") or []) if w)
            if why != (sw.get("blocked") or ""):
                changed = True
                if why:
                    sw["blocked"] = why
                    t["needs"] = f"blocked: {why}. Start it anyway, or discard it"
                    blocked.append((tid, why))
                else:
                    sw.pop("blocked", None)
                    t["needs"] = ""
                t["updated"] = store.now()
            sw["text"] = plain(sw)
            want = ([{"label": holds.RELEASE_LABEL, "text": holds.RELEASE_TEXT, "rec": False}] if holds.hold_of(t) else []) \
                + [dict(o) for o in OPTIONS]             # a hold's release button next to start / discard, never instead
            if [o.get("label") for o in t.get("options") or []] != [o["label"] for o in want]:
                t["options"] = want
                changed = True
            if not refusal(t, "rule"):
                ready.append((tid, "the board started it: " + " and ".join(words(c) for c in sw["conds"])))
    for tid, why in blocked:                         # told once, when it becomes blocked
        store.log_decision({"thread": tid, "decision": "start-when-blocked", "source": "rule",
                            "reason": f"its start condition can no longer happen: {why}"})
        events.record_event(tid, "blocked", f"waiting to start, but {why}: start it anyway or discard it",
                            events.event_level("ask-user", ""))
    for tid, why in ready:
        if start(tid, why, "rule"):
            started.append(tid)
    if changed and not started:
        store.save_and_push()
    return started


def _check_prs(asks: list[tuple[str, dict[str, Any]]]) -> bool:
    """Ask gh about each pull request (outside the lock). True when one turned out merged or closed."""
    changed = False
    for _tid, c in asks:
        state = pr_state(c["pr"])
        with store.lock:
            if state and state != c.get("prState"):
                c["prState"] = state
                changed = True
            if state == "MERGED":
                c["met"] = store.now()
    return changed


def _ask_gh(asks: list[tuple[str, dict[str, Any]]]) -> None:
    try:
        if _check_prs(asks):
            store.save_and_push()
    finally:
        _pr_busy.release()


def short(sw: dict[str, Any] | None) -> str:
    return textrules.short((sw or {}).get("text") or "", 200)
