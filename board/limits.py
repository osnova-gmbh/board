"""The account's usage limit. A run or a decision that ends at it is nobody's question: the thread waits for the reset
(a ground outside the thread, shown on its row) and the board goes on by itself once the time has come.

  a run ends at the limit       its message starts again after the reset. It is the same message, so the go-aheads it
                                carried still hold: nothing ran on them
  a decision ends at the limit  the thread's last answer is decided again after the reset
The reset time is read from the notice ("resets 4:30am (Europe/Berlin)") as a time of day on this PC's clock. When the
notice names none, or one that has passed, the board tries again after RETRY_SECS; a try that ends at the limit again
simply waits again. The user can go on at any time: whatever they send or click takes the wait off.
ORCH, reviews and probes are left out: their runs end as a failed run with the notice as its text.

The same wait carries the board's own rests (rest, retry_run): a brake, an engine that failed or gave no answer, a
decision the board's restart cut off, a run that broke off. None of these is a question the user's policy keeps for the
user, so the thread counts as working, the orchestrator's row hears about it as a board event, and the board goes on by
itself when the rest is over."""
import calendar
import re
import time
from typing import Any
from . import retries
from . import brakes, decisions, events, runs, status, store, textrules, threads
from .engines import wording
from .shapes import Message, Thread

NOTICE = wording.NOTICE          # the notices of an agent CLI whose account stops: engines/wording.py
RESETS = re.compile(r"(?i)\b(?:resets?|try\s+again|until)\s+(?:at\s+|on\s+|in\s+)?(?P<when>[^\n|\"]{1,60})")
ISO = re.compile(r"\b(?P<d>\d{4}-\d{2}-\d{2})[T ](?P<t>\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(?P<z>Z|[+-]\d{2}:?\d{2})?")
SPAN = re.compile(r"(?i)\b(?P<n>\d{1,3})\s*(?P<u>d|days?|h|hours?|hrs?|m|min|mins|minutes?)\b")
SPAN_SECS = {"d": 86400, "h": 3600, "m": 60}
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


def until(when: str | None, now: float | None = None, engine: str = "") -> str:
    """When the board tries again, as the board stamps time: the notice's time of day on this PC's clock plus a small
    margin; RETRY_SECS from now when it names no time, or one that has passed. When the notice gives no usable time
    (a time of day that has passed, a date with no time, no time at all) while the engine's account is known out
    until later (state["accounts"]): that reset plus the margin, never a guess sooner than what the board knows
    (18 Dec: 'resets 11am' read at 13:48 retried every 30 minutes until the next morning; 19 Dec, scratch board:
    the decision engine's 'Dec 22' cut codex's known 3-day reset down to 30 minutes in mark_out)."""
    now = time.time() if now is None else now
    at = reset_at(when, now)
    if not at and engine:
        from . import continuity
        back = continuity.back_at(engine, _stamp(now))
        if back:
            at = continuity._secs(back)
    return _stamp(at + MARGIN_SECS if at else now + RETRY_SECS)


def reset_at(when: str | None, now: float) -> float:
    """The reset the notice names, in seconds since the epoch; 0 when it names none, or one that has passed."""
    at = exact(when or "", now)
    m = None if at else CLOCK.search(when or "") or CLOCK24.search(when or "")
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
    return at


def exact(when: str, now: float) -> float:
    """The reset in seconds since the epoch when the notice names it exactly: a full date and time
    ("2026-12-18T22:34:56Z": UTC, or the offset it names; with neither, this PC's clock), or a span from now ("in 6
    days, 23 hours", "3h"). 0 when it names neither, or a time that has passed."""
    iso = ISO.search(when)
    if iso:
        y, mo, d = (int(x) for x in iso.group("d").split("-"))
        h, mi = (int(x) for x in iso.group("t").split(":"))
        z = iso.group("z") or ""
        if z:
            off = 0 if z == "Z" else (1 if z[0] == "+" else -1) * (int(z[1:3]) * 3600 + int(z[-2:]) * 60)
            at = float(calendar.timegm((y, mo, d, h, mi, 0, 0, 0, 0)) - off)
        else:
            at = time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))
        return float(at) if at > now else 0.0
    if CLOCK.search(when) or CLOCK24.search(when) or DATE.search(when):
        return 0.0                                   # a time of day: until() reads it as one
    secs = sum(int(m.group("n")) * SPAN_SECS[m.group("u")[0].lower()] for m in SPAN.finditer(when))
    return now + secs if secs else 0.0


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
    from . import continuity
    eng = continuity.account(continuity.engine_of(t)) if what == "run" else ""
    t["limit"] = {"until": until(when, engine=eng), "when": when, "msg": msg.get("id"), "what": what, "at": store.now(),
                  **({"engine": eng} if eng else {})}     # whose account the wait is for (threads.change_engine)
    retries.record(t, "limit", "usage-limit", retries.count(t, "limit") + 1, t["limit"]["until"])
    if what == "decision":
        t["limit"]["decisionRevision"] = t.get("decisionRevision", 0)
    status.park(tid, t, msg, "the usage limit to reset" + ("" if when == "unknown time" else f" ({when})"),
                check_latest=False, ground={"on": "outside", "why": why(when)}, ask=False)   # the board goes on by itself
    t["lastDecision"] = {"kind": "park", "words": "waits", "short": "the usage limit has to reset",
                         "reason": why(when), "at": store.now(), "source": "rule"}
    store.log_decision({"thread": tid, "decision": "limit-wait", "what": what, "until": t["limit"]["until"], "resets": when,
                        "source": "rule", "reason": "the account's usage limit: nobody's question, the board goes on after the reset",
                        "inputs": {"run": msg.get("id")}, **({"also": also} if also else {})})


REST_WORDS = {"brake": "a brake of the decision engine", "engine": "the decision engine failed",
              "restart": "the board restarted while the orchestrator was deciding", "stuck": "no progress",
              "retry": "the run broke off"}
RETRY_SECS_RUN = (120, 600, 1800)      # a run that broke off starts again after these waits; after the last one it stops
ENGINE_REST_SECS = (300, 900, 1800, 3600)   # the engine failed: decided again after these waits (the last one repeats)


ESCALATE_AFTER = 3      # rests in a row on the same ground: from the 3rd on the orchestrator hears it "soon", not as a digest
BRAKE_RESTS_MAX = 6     # brake rests since the user last wrote: after the 6th the thread stops going on by itself
# Every rest that can come back with the same ground has the one cap (a stuck thread rested hourly for 20 hours on 12-13 Dec
# because only brake rests were counted). A "retry" has its own, shorter one (RETRY_SECS_RUN), and a usage limit is no series.
CAPPED_RESTS = ("brake", "stuck", "engine")


def _user_id(tid: str) -> str:
    user = store.last_user_message(tid, store.state["messages"])
    return str(user.get("id") or user.get("at") or "")


def rests_in_a_row(tid: str, kind: str) -> int:
    """How often the thread already rested on this ground in a row: for a brake, every brake rest since the user
    last wrote (the thread decides and spends between them); for the engine, every rest since its last real decision."""
    t = store.state["threads"].get(tid, {})
    if kind == "brake" and "brakeRests" in t:
        saved = t["brakeRests"]
        # A delayed answer may be appended after the rest for a message sent before it.
        same_series = saved["user"] == _user_id(tid) or brakes.user_spoke_at(tid, store.state["messages"]) < saved["at"]
        return int(saved["count"]) if same_series else 0
    if retries.count(t, kind):
        return retries.count(t, kind)
    if kind in t.get("decisionRests", {}):
        return int(t["decisionRests"][kind])
    # Seed old threads from the available journal once. Further rests survive log rotation.
    since = brakes.user_spoke_at(tid, store.state["messages"]) if kind == "brake" else ""
    n = 0
    for d in reversed(store.recent_decisions(tid, n=store.INDEX_KEEP)):
        if since and (d.get("at") or "") < since:
            break
        if d.get("decision") == "rest" and d.get("rest") == kind:
            n += 1
        elif kind != "brake" and d.get("decision") in ("continue", "review", "ask-user", "complete", "park", "pause", "spawn"):
            break
    return n


def rest(tid: str, t: Thread, msg: Message, until_s: float, kind: str, why_text: str, what: str = "decision",
         event: bool = True) -> None:
    """The thread rests on a ground of the board's own (kind: one of REST_WORDS) and the board goes on by itself at
    until_s: msg's answer is decided again ('decision'), or msg's run is continued ('retry'). Not "needs you": the
    row shows it as working with the reason, and the orchestrator's row hears about it as a board event (unless the
    thread already rested on the same ground: one event per rest, not one per retry). A ground that keeps coming
    back is raised: from the ESCALATE_AFTER-th rest in a row the event is "soon", and after BRAKE_RESTS_MAX rests of a capped kind (CAPPED_RESTS)
    since the user last wrote the thread no longer goes on by itself: the orchestrator gets it (a looping thread could
    otherwise spend its hourly cap without end). Under the lock."""
    before = rests_in_a_row(tid, kind)
    if kind in CAPPED_RESTS and before >= BRAKE_RESTS_MAX:
        said = (f"the thread hit a brake {before + 1} times since the user last wrote" if kind == "brake"
                else f"the thread rested {before + 1} times in a row on the same ground ({REST_WORDS.get(kind, kind)})")
        item = (f"{said} ({textrules.short(why_text, 120)}); the board stopped letting it go on by itself: look at "
                "why it keeps looping, then continue, redirect or stop it")
        retries.exhaust(tid, t, msg, kind, kind, before + 1, item, f"too many {kind} rests in a row")
        return
    if kind == "engine":
        retries.reset(t, "decision")
    if kind == "brake":
        t["brakeRests"] = {"user": _user_id(tid), "count": before + 1, "at": store.now()}
    if kind in (*CAPPED_RESTS, "restart"):
        retries.record(t, kind, kind, before + 1, _stamp(until_s))
    urgent = before + 1 >= ESCALATE_AFTER
    again = (t.get("lastDecision") or {}).get("rest") == kind and not urgent
    t["limit"] = {"until": _stamp(until_s), "when": "", "msg": msg.get("id"), "what": what, "at": store.now(),
                  "rest": kind, "why": textrules.short(why_text, 240)}
    if what == "decision":
        t["limit"]["decisionRevision"] = t.get("decisionRevision", 0)
    at = time.strftime("%H:%M", time.localtime(until_s))
    status.park(tid, t, msg, f"{REST_WORDS.get(kind, kind)}: the board goes on by itself at {at}", check_latest=False,
                ground={"on": "board", "why": textrules.short(why_text, 200) + ". Nothing for you to do"}, ask=False)
    t["needs"] = ""
    if kind == "brake" and brakes.is_continue_brake(why_text):
        t["options"] = status.recovery_options(why_text, t.get("options"), rec=False)
    t["lastDecision"] = {"kind": "park", "words": "rests", "short": f"rests until {at}: {textrules.short(why_text, 50)}",
                         "reason": why_text, "at": store.now(), "source": "rule", "rest": kind}
    store.log_decision({"thread": tid, "decision": "rest", "rest": kind, "what": what, "until": t["limit"]["until"],
                        "source": "rule", "brake": True, "reason": why_text, "inputs": {"run": msg.get("id")}})
    if event and not again:
        line = f"{REST_WORDS.get(kind, kind)} ({textrules.short(why_text, 110)}); the board goes on by itself at {at}"
        if urgent:
            line = f"rested {before + 1} times in a row on this ground: " + line
        store.state.setdefault("restEvents", []).append({"thread": tid, "line": line, **({"level": "soon"} if urgent else {})})


def handoff(tid: str, t: Thread, msg: Message, item: str, why_text: str, from_agent: bool = True) -> bool:
    """The thread's report names something still open that its agent can't do in its own session (no Docker, no
    tool, no access), or that it came back with unchanged after it was sent on: the item goes to the orchestrator's
    row as a board event, to do it or route it. Not "needs you": the row says the orchestrator has it. The next run
    of the thread (the orchestrator's message, or the user's) takes the mark off. True when the item is new (an event
    goes out). Under the lock."""
    item = " ".join(str(item or "").split())
    first = (t.get("handoff") or {}).get("item") != textrules.short(item, 300)
    t["handoff"] = {"item": textrules.short(item, 300), "why": textrules.short(why_text, 200), "msg": msg.get("id"),
                    "at": store.now(), "fromAgent": from_agent}
    status.park(tid, t, msg, f"the orchestrator has it: {textrules.short(item, 200)}", check_latest=False,
                ground={"on": "orchestrator", "why": textrules.short(why_text, 200) + ". Nothing for you to do"}, ask=False)
    t["needs"], t["complete"] = "", False
    t["lastDecision"] = {"kind": "park", "words": "with the orchestrator", "short": textrules.short(item, 70),
                         "reason": why_text, "at": store.now(), "source": "rule", "handoff": True}
    store.log_decision({"thread": tid, "decision": "handoff", "item": textrules.short(item, 300), "reason": why_text,
                        "source": "rule", "brake": True, "inputs": {"run": msg.get("id")}})
    if first:
        store.state.setdefault("restEvents", []).append(
            {"thread": tid, "kind": "handoff",
             "line": f"still open: {textrules.quoted_item(textrules.short(item, 200), from_agent)} ({textrules.short(why_text, 100)}). "
                     "Do it yourself or route it (a thread of its own, or a message to this thread); it is not the user's"})
    return first


def flush_rest_events() -> None:
    """The rests noted under the lock go to the orchestrator's row as board events (events.record_event takes the
    lock itself, so they are sent from here). Called after a rest, outside the lock."""
    with store.lock:
        evs = store.state.pop("restEvents", None) or []
    for e in evs:
        kind = e.get("kind") or "rest"
        events.record_event(e["thread"], kind, e["line"], e.get("level") or events.event_level(kind, ""))


def retry_run(tid: str, t: Thread, msg: Message, why_text: str) -> bool:
    """A run of a work thread broke off (failed or went silent; not stopped, not the usage limit): the board continues
    it by itself after a short wait, at most len(RETRY_SECS_RUN) times in a row; after that the run goes to the
    orchestrator as a board event (broke_off_again), never to "needs you". True when the board took it (a retry or the
    hand-over); False for the threads it leaves alone (ORCH, probes, reviews, a thread on hold). Under the lock."""
    if tid == "ORCH" or t.get("kind") in ("probe", "review") or t.get("hold") or t.get("held"):
        return False
    from . import cloudturns
    blocked = cloudturns.reason(tid, t, str(msg.get("id") or ""))
    if blocked:
        t["needs"] = blocked
        t.pop("limit", None)
        return False
    floor = 0.0
    from . import cloud
    if t.get("cloud") and cloud.provider(t) == cloud.CLAUDE and not cloud.session(t):
        # the retry needs a new cloud session, so a launch slot: while the board's launch queue is backed off past the
        # usual wait, the retry waits for the queue instead of claiming one more slot behind it (19 Dec)
        floor = cloud.launch_queue_until()
    failure = "silence" if msg.get("stalled") else "cloud" if t.get("cloud") else "run"
    attempt, due_at = retries.schedule_run(t, msg, failure, RETRY_SECS_RUN, floor)
    if due_at:
        rest(tid, t, msg, store.ts(due_at), "retry", why_text, what="retry")
    else:
        broke_off_again(tid, t, msg, attempt, why_text, failure)
    return True


def broke_off_again(tid: str, t: Thread, msg: Message, times: int, why_text: str, failure: str = "crash") -> None:
    """The board's own retries are used up: the run goes to the orchestrator's row as a board event (handoff), to
    look at why it keeps breaking off and continue it or route it. The thread counts as working. Under the lock."""
    retries.exhaust(tid, t, msg, "run", failure, times,
                    f"the run broke off {times} times in a row ({textrules.short(why_text, 140)}); the board "
                         "stopped retrying: find out why, then continue it or route it",
            "the board's automatic retries are used up")


def engine_rest_secs(tid: str) -> float:
    """How long a thread whose decision engine failed rests: longer each time it failed again in a row."""
    n = rests_in_a_row(tid, "engine")
    return ENGINE_REST_SECS[min(n, len(ENGINE_REST_SECS) - 1)]


def due(now: str | None = None) -> list[tuple[str, dict[str, Any]]]:
    """The threads whose wait is over, and where it no longer applies (the user went on, the thread is closed): those
    lose the mark here. Under the lock."""
    from . import continuity                    # (continuity imports limits lazily too)
    now = now or store.now()
    out: list[tuple[str, dict[str, Any]]] = []
    for tid, t in store.state["threads"].items():
        lim = t.get("limit")
        if not isinstance(lim, dict):
            continue
        mine = [m for m in store.state["messages"] if m["thread"] == tid and m.get("state") != "deleted"]
        at = next((i for i, m in enumerate(mine) if m.get("id") == lim.get("msg")), -1)
        # what is queued behind the message waits its turn; anything else after it means somebody went on
        # a wait set before the run started (runs.start_run's known-out guard, continuity.rehome_one) keeps its
        # message queued; one set when the run ended keeps it failed
        expect = ("answered",) if lim.get("what") == "decision" else ("failed", "queued") if lim.get("prestart") else ("failed",)
        moved_on = (at < 0 or any(m.get("state") != "queued" for m in mine[at + 1:]) or t.get("status") == "done"
                    or t.get("held") or mine[at].get("state") not in expect)
        if lim.get("what") == "decision" and lim.get("decisionRevision", 0) != t.get("decisionRevision", 0):
            moved_on = True
        if at >= 0 and mine[at].get("review") and mine[at].get("reviewRevision", 0) != t.get("decisionRevision", 0):
            moved_on = True
        if moved_on:
            t.pop("limit", None)
        elif tid not in store.procs and (str(lim.get("until") or "") <= now or continuity.outage_back(lim, now)
                                         or (lim.get("prestart") and continuity.proven_in(str(lim.get("engine") or "")))):
            # an outage wait also ends once an engine of its order is in again; a wait for one engine's reset once a run
            # or a probe on it worked
            out.append((tid, dict(lim)))
    return out


def resume_due(now: str | None = None) -> list[str]:
    """Called every few seconds by the board: every thread whose wait for the reset is over goes on. A run starts
    again with the message it had; a decision is asked again. Returns the threads it moved."""
    moved: list[str] = []
    with store.lock:
        waiting = due(now)[:runs.RESUME_PER_ROUND]     # the rest wait for the next round: a restart does not wake them all at once
    for tid, lim in waiting:
        with store.lock:
            t = store.state["threads"].get(tid)
            msg = next((m for m in store.state["messages"] if m.get("id") == lim.get("msg")), None)
            if not t or not msg or t.get("limit") != lim or tid in store.procs:
                continue
            from . import cloudturns
            blocked = cloudturns.reason(tid, t, str(msg.get("id") or ""))
            if blocked:
                t["needs"] = blocked
                t.pop("limit", None)
                continue
            if t.get("hold") or (lim.get("what") == "decision" and lim.get("decisionRevision", 0) != t.get("decisionRevision", 0)):
                t.pop("limit", None)
                continue
            t.pop("limit", None)
            if lim.get("outage"):
                # counted on the thread, so a restart keeps it: past continuity.RESUMES_MAX the next outage asks the user
                t.setdefault("outageResumes", []).append(store.now())
                t.pop("parked", None)
            if lim.get("what") == "run":
                store.preserve_finished(msg, carry_authority=True)
                for key in ("limit", "answer", "answeredAt", "cost", "live"):
                    msg.pop(key, None)
                msg["state"] = "queued"
            revision = t.get("decisionRevision", 0)
            tries = retries.count(t, "run", int(msg.get("retryTry") or 0) + 1)       # a run that broke off: which try the next one is
        over = (f"the rest is over ({REST_WORDS.get(lim['rest'], lim['rest'])}): the board goes on" if lim.get("rest")
                else "an engine of the thread's order is in again after the outage: the same message starts again"
                if lim.get("outage") else "the usage limit's reset time has come: the board goes on")
        store.log_decision({"thread": tid, "decision": "outage-resume" if lim.get("outage") else "limit-over",
                            "what": lim.get("what"), "source": "rule", "reason": over, "inputs": {"run": lim.get("msg")},
                            **({"rest": lim["rest"]} if lim.get("rest") else {}),
                            **({"outage": lim["outage"]} if lim.get("outage") else {})})
        if lim.get("what") == "retry":
            # the run that broke off goes on as a new turn: a continue from the board, no go-ahead of the old one
            threads.enqueue(tid, f"Orchestrator: the last run broke off ({textrules.short(lim.get('why'), 160)}). Continue "
                            f"where you stopped ({time.strftime('%H:%M')}): check what is already done, finish the rest, "
                            "and report.", by_orch=True, orch_kind="retry", orch_reason=over, retryTry=tries)
            moved.append(tid)
        elif lim.get("what") == "run":
            runs.start_run(tid, msg)
            moved.append(tid)
        else:
            reason = "the rest is over" if lim.get("rest") else "the usage limit has reset"
            review_id = msg["id"] if msg.get("review") else None
            picked = decisions.redecide_waiting(reason, only=[tid], review_msg_id=review_id, expected_revision=revision)
            if picked:
                moved.append(tid)
                continue
            with store.lock:
                # A concurrent action supersedes this retry. Never overwrite its new timer or question.
                latest = next((m for m in reversed(store.state["messages"])
                               if m["thread"] == tid and m.get("state") != "deleted"), None)
                if (store.state["threads"].get(tid) is not t or t.get("limit") or t.get("hold") or t.get("held")
                        or t.get("status") == "done" or t.get("waitFor") or status.asks_user(tid, t)
                        or t.get("decisionRevision", 0) != revision or (review_id and latest is not msg)):
                    continue
                attempts = retries.count(t, "redecide", int(lim.get("attempts", 0))) + 1
                if attempts >= BRAKE_RESTS_MAX:
                    retries.exhaust(tid, t, msg, "redecide", "redecide", attempts,
                                    "The review verdict could not be decided after repeated attempts." if review_id else
                                    "The board could not decide the answer after repeated attempts.",
                                    "review decision retries exhausted" if review_id else "decision retries exhausted")
                else:
                    t["limit"] = dict(lim, until=_stamp(time.time() + AGAIN_SECS), attempts=attempts)
                    retries.record(t, "redecide", "redecide", attempts, t["limit"]["until"])
    if waiting:
        store.save_and_push()
        flush_rest_events()
    return moved
