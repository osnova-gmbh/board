"""The account's usage limit. A run or a decision that ends at it is nobody's question: the thread waits for the reset
(a ground outside the thread, shown on its row) and the board goes on by itself once the time has come.

  a run ends at the limit       its message starts again after the reset. It is the same message, so the go-aheads it
                                carried still hold: nothing ran on them
  a decision ends at the limit  the thread's last answer is decided again after the reset
The reset time is read from the notice ("resets 4:30am (Europe/Berlin)") as a time of day on this PC's clock. When the
notice names none, or one that has passed, the board tries again after RETRY_SECS; a try that ends at the limit again
simply waits again. The user can go on at any time: whatever they send or click takes the wait off.
ORCH, reviews and probes are left out: their runs end as a failed run with the notice as its text."""
import re
import time
from typing import Any
from . import decisions, runs, status, store, textrules
from .shapes import Message, Thread

NOTICE = re.compile(r"(?i)\b(?:hit|reached)\s+(?:your|the)\s+(?:[\w-]+\s+){0,3}limit\b|"
                    r"\b(?:usage|session|weekly|[\w-]+-hour)\s+limit\s+(?:reached|hit|exceeded)\b")
RESETS = re.compile(r"(?i)\b(?:resets?|try\s+again)\s+(?:at\s+|on\s+|in\s+)?(?P<when>[^\n|\"]{1,60})")
CLOCK = re.compile(r"(?i)\b(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)\b")
CLOCK24 = re.compile(r"\b(?P<h>[01]?\d|2[0-3]):(?P<m>[0-5]\d)\b")
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DATE = re.compile(r"(?i)\b(?P<mon>" + "|".join(MONTHS) + r")[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<year>\d{4}))?\b")
MAX_NOTICE = 300              # a longer text is a report that talks about limits, not the notice itself
RETRY_SECS = 1800             # no usable time in the notice: try again this much later
MARGIN_SECS = 90              # after the reset time, before the first try
NEAR_SECS = 6 * 3600          # a reset time that has passed today means tomorrow only when that is this near
JUST_SECS = 600               # a reset time that passed this recently: try again right away
AGAIN_SECS = 120              # the thread was busy with something else when its time came: look again this much later


def notice(text: str | None) -> str:
    """'' when the text is no usage-limit notice of an agent CLI; else when it says the limit resets ('4:30am
    (Europe/Berlin)'), or 'unknown time'. Only a short text counts."""
    text = " ".join((text or "").split())
    if not text or len(text) > MAX_NOTICE or not NOTICE.search(text):
        return ""
    when = RESETS.search(text)
    return (when.group("when").strip(" .·∙,;") if when else "") or "unknown time"


def until(when: str | None, now: float | None = None) -> str:
    """When the board tries again, as the board stamps time: the notice's time of day on this PC's clock plus a small
    margin; RETRY_SECS from now when it names no time, or one that has passed."""
    now = time.time() if now is None else now
    m = CLOCK.search(when or "") or CLOCK24.search(when or "")
    at = 0.0
    if m:
        hour, minute, ap = int(m.group("h")), int(m.group("m") or 0), (m.groupdict().get("ap") or "").lower()
        if not ap or 1 <= hour <= 12:
            hour = hour % 12 + (12 if ap == "pm" else 0) if ap else hour
            day, date = time.localtime(now), DATE.search(when or "")
            if date:                                 # "Dec 10th, 2026 10:40 AM": the day is named
                month = MONTHS.index(date.group("mon").lower()[:3]) + 1
                year = int(date.group("year") or day.tm_year)
                at = time.mktime((year, month, int(date.group("day")), hour, minute, 0, 0, 0, -1))
                at = at if at > now else 0.0
            else:
                at = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, hour, minute, 0, 0, 0, -1))
                if 0 <= now - at <= JUST_SECS:
                    at = now                         # it has only just passed: the limit is over, or will be in a moment
                elif at <= now:
                    at = at + 86400 if at + 86400 - now <= NEAR_SECS else 0.0
    return _stamp(at + MARGIN_SECS if at else now + RETRY_SECS)


def _stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def why(when: str) -> str:
    """The ground in plain words, as the thread's row shows it."""
    at = "" if when in ("", "unknown time") else f" ({textrules.short(when, 60)})"
    return f"the account's usage limit: it resets by itself{at}, and the board goes on then. Nothing for you to do"


def hold(tid: str, t: Thread, msg: Message, what: str, when: str = "", also: str = "") -> None:
    """The thread waits for the reset. what: 'run' (msg's run ended at the limit) or 'decision' (the engine did while
    deciding msg's answer). also: what else went wrong, for the record. Under the lock."""
    when = when or str(msg.get("limit") or "") or "unknown time"
    t["limit"] = {"until": until(when), "when": when, "msg": msg.get("id"), "what": what, "at": store.now()}
    status.park(tid, t, msg, "the usage limit to reset" + ("" if when == "unknown time" else f" ({when})"),
                check_latest=False, ground={"on": "outside", "why": why(when)}, ask=False)   # the board goes on by itself
    t["lastDecision"] = {"kind": "park", "words": "waits", "short": "the usage limit has to reset",
                         "reason": why(when), "at": store.now(), "source": "rule"}
    store.log_decision({"thread": tid, "decision": "limit-wait", "what": what, "until": t["limit"]["until"], "resets": when,
                        "source": "rule", "reason": "the account's usage limit: nobody's question, the board goes on after the reset",
                        "inputs": {"run": msg.get("id")}, **({"also": also} if also else {})})


def due(now: str | None = None) -> list[tuple[str, dict[str, Any]]]:
    """The threads whose wait is over, and where it no longer applies (the user went on, the thread is closed): those
    lose the mark here. Under the lock."""
    now = now or store.now()
    out: list[tuple[str, dict[str, Any]]] = []
    for tid, t in store.state["threads"].items():
        lim = t.get("limit")
        if not isinstance(lim, dict):
            continue
        mine = [m for m in store.state["messages"] if m["thread"] == tid and m.get("state") != "deleted"]
        at = next((i for i, m in enumerate(mine) if m.get("id") == lim.get("msg")), -1)
        # what is queued behind the message waits its turn; anything else after it means somebody went on
        moved_on = (at < 0 or any(m.get("state") != "queued" for m in mine[at + 1:]) or t.get("status") == "done"
                    or t.get("held") or mine[at].get("state") != ("failed" if lim.get("what") == "run" else "answered"))
        if moved_on:
            t.pop("limit", None)
        elif tid not in store.procs and str(lim.get("until") or "") <= now:
            out.append((tid, dict(lim)))
    return out


def resume_due(now: str | None = None) -> list[str]:
    """Called every few seconds by the board: every thread whose wait for the reset is over goes on. A run starts
    again with the message it had; a decision is asked again. Returns the threads it moved."""
    moved: list[str] = []
    with store.lock:
        waiting = due(now)
    for tid, lim in waiting:
        with store.lock:
            t = store.state["threads"].get(tid)
            msg = next((m for m in store.state["messages"] if m.get("id") == lim.get("msg")), None)
            if not t or not msg or t.get("limit") != lim or tid in store.procs:
                continue
            if t.get("hold"):                        # on hold: nothing starts it by itself
                t.pop("limit", None)
                continue
            t.pop("limit", None)
            if lim.get("what") == "run":
                for key in ("limit", "answer", "answeredAt", "cost", "live"):
                    msg.pop(key, None)
                msg["state"] = "queued"
        store.log_decision({"thread": tid, "decision": "limit-over", "what": lim.get("what"), "source": "rule",
                            "reason": "the usage limit's reset time has come: the board goes on", "inputs": {"run": lim.get("msg")}})
        if lim.get("what") == "run":
            runs.start_run(tid, msg)
            moved.append(tid)
        elif decisions.redecide_waiting("the usage limit has reset", only=[tid]):
            moved.append(tid)
        else:
            with store.lock:                         # something else is going on in the thread just now: look again soon
                if tid in store.state["threads"]:
                    store.state["threads"][tid]["limit"] = dict(lim, until=_stamp(time.time() + AGAIN_SECS))
    if waiting and not moved:
        store.save_and_push()
    return moved
