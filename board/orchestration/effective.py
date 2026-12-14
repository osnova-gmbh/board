"""Where a thread stands, in one place: effective_state() reads the fields the board keeps for every way a thread is
stopped, held or delayed (docs/thread-stops.md) and answers with one value: the page's state, the blocker, its kind, who
has to act, and the time at which the owner changes.

It is a read-only view. Nothing here writes to a thread, and no reader uses it to decide anything yet except the page's
payload, which carries it as thread["effective"]. The old fields stay the truth.

    state    "working" | "needs" | "done": the page's three tabs and nothing else
    blocker  "" (activity or no stop) | "rest" | "wait" | "hold" | "needs"
    kind     the reason class ("usage-limit", "brake", "stuck", "orchestrator", "start-when", "review", "accept", ...)
    owner    "board" | "orchestrator" | "user": who has to act. A wait is the board's (it checks the condition), whoever
             set it; a hand-over is the orchestrator's
    until    when the owner changes, "" only for what is the user's own to answer
    since    when the thread came to stand here
    why      one plain sentence

The rule it makes visible: a thread in "working" has a clock that ends it. Every stop the board or the orchestrator owns
has an `until`; at `until` the owner becomes the user and the state is "needs" (kind "expired:<kind>"). A stop that
carries no clock of its own gets the default below.

Assumption: the default clocks are guesses from the durations of 3 to 13 Dec (28 orchestrator holds up to 40 hours old,
a wait of 27 hours, three parks on "something outside" of 39 to 45 hours, a hand-over of 4.6 hours). They are one table
and cheap to change."""
import calendar
import time
from dataclasses import dataclass, replace
from typing import Any

HOUR = 3600
CLOCKS = {
    "hold-orchestrator": 24 * HOUR,   # Assumption: a hold the orchestrator set, then it is on the user's screen
    "hold-user": 3 * 24 * HOUR,       # Assumption: the user's own hold gets a review date; it is never lifted by itself
    "wait": 24 * HOUR,                # Assumption: a wait or a start condition with no time in it
    "wait-review": 2 * HOUR,          # Assumption: a review that has not come back
    "park-outside": 24 * HOUR,        # Assumption: "waits for something outside", which nothing checks
    "handoff": 4 * HOUR,              # Assumption: an item the orchestrator was given
    "rest-max": 7 * 24 * HOUR,        # Assumption: no rest is longer than a week, whatever its notice says
    "idle-working": 30 * 60,          # the page's "working with nothing going" (rounds.IDLE_WORKING_MIN)
}
REST_KINDS = {"brake": "brake", "stuck": "stuck", "engine": "engine failed", "retry": "run broke off", "restart": "restart"}


@dataclass(frozen=True)
class Effective:
    state: str
    blocker: str
    kind: str
    owner: str
    until: str
    since: str
    why: str
    also: str = ""     # what else holds the thread under this blocker: a start condition or a wait the hold sits on

    def as_dict(self) -> dict[str, str]:
        return dict(self.__dict__)       # every field is a string: asdict's deep copy cost 50 ms per page build


@dataclass(frozen=True)
class Facts:
    """What the board knows about a thread that is not in its own fields."""
    running: bool = False         # a run, a decision, a summary or a probe is going, or a message is queued to run
    card: bool = False            # a permission card of the thread waits for an answer
    review_going: bool = False    # the review the thread waits for is going


def ts(s: Any) -> int:
    """Seconds since the epoch for the board's UTC stamps (0 if unreadable); store.ts, without importing the store
    (the store imports the page's payload, which carries this view)."""
    try:
        return calendar.timegm(time.strptime(s or "", "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0


def hold_of(t: dict[str, Any]) -> dict[str, Any] | None:
    h = t.get("hold")
    return h if isinstance(h, dict) else None


def facts_of(tid: str, t: dict[str, Any], msgs: list[dict[str, Any]], card: bool, threads: dict[str, Any],
             procs: Any = ()) -> Facts:
    """The facts for one thread. msgs: the thread's own messages; procs: the threads with a run process. Under the lock."""
    live = {"running", "steering", "intake"}
    ended = (t.get("run") == "running" and tid not in procs and bool(msgs)      # the run ended, the flag still says running
             and not any(m.get("state") in live for m in msgs) and t.get("needs") != "compacting the conversation…"
             and msgs[-1].get("state") in ("answered", "stopped", "failed"))
    running = (tid in procs or (t.get("run") == "running" and not ended) or bool(t.get("deciding")) or bool(t.get("needAfterSummary"))
               or bool(t.get("waitingProbe"))
               or any(m.get("state") in ("queued", "running", "steering", "pending", "intake") for m in msgs
                      if not (m.get("state") == "pending" and t.get("startWhen"))))
    rid = str(t.get("waitingReview") or "")
    rv = threads.get(rid) or {}
    going = bool(rid) and rv.get("kind") == "review" and not rv.get("reviewDone") and rv.get("status") != "done"
    return Facts(running=running, card=card, review_going=going)


def _at(s: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(s))


def _clock(since: Any, secs: float, now_s: float) -> str:
    """since + secs as a stamp; "" when the stop has no usable start time (a record from before the board stamped them: it
    has no clock to run out). Never "now": the same thread always gives the same answer (the page's feed compares it
    text for text)."""
    base = ts(since)
    return _at(base + secs) if base else ""


def _conds_at(conds: Any) -> float:
    """The latest time a list of conditions names, when every condition is a time: the wait then ends by itself."""
    if not isinstance(conds, list) or not conds or not all(isinstance(c, dict) and c.get("at") for c in conds):
        return 0.0
    return max(ts(c["at"]) for c in conds)


def expired_note(e: Effective, short: Any = str) -> str:
    """For a stop the board or the orchestrator owned whose clock ran out: what to tell the orchestrator, else "". The
    user's own hold, "working with nothing going" (the rounds' idle-working) and a review that is late are not it."""
    if not e.kind.startswith("expired:") or e.kind in ("expired:user", "expired:idle-working", "expired:review"):
        return ""
    return f"its {e.kind[8:]} stop ran out of time ({short(e.why)}): release it, close it, or say what it waits for"


def under(t: dict[str, Any]) -> str:
    """What a hold covers: the start condition or the wait the thread has under it, in plain words."""
    sw, wf = t.get("startWhen"), t.get("waitFor")
    parts = []
    if isinstance(sw, dict):
        parts.append("waits to start: " + str(sw.get("text") or "its start condition"))
    if isinstance(wf, dict):
        parts.append("waits for: " + str(wf.get("text") or "its wait"))
    return "; ".join(parts)


def effective_state(tid: str, t: dict[str, Any], now_s: float | None = None, facts: Facts | None = None) -> Effective:
    """The thread's effective state. Pure: reads t and facts, writes nothing."""
    now_s = time.time() if now_s is None else now_s
    f = facts or Facts()
    since = str(t.get("updated") or "")

    def out(state: str, blocker: str, kind: str, owner: str, until: str, why: str, at: str = "") -> Effective:
        if until and owner != "user" and now_s >= ts(until):
            return Effective("needs", blocker, "expired:" + kind, "user", until, until, why)
        return Effective(state, blocker, kind, owner, until, at or since, why)

    if t.get("status") == "done":
        return Effective("done", "", "done", "", "", since, "closed")
    if f.card:
        return Effective("needs", "needs", "card", "user", "", since, "a permission card waits for an answer")
    if f.running:
        return Effective("working", "", "activity", "board", "", since, "a run, a decision, a summary or a queued message is going")

    h = hold_of(t)
    if h:
        mine = h.get("by") == "user"
        why = str(h.get("why") or "on hold")
        until = _clock(h.get("at"), CLOCKS["hold-user" if mine else "hold-orchestrator"], now_s)
        # A hold wins over a start condition or a wait it sits on ("plan only: nothing starts until the user says go"): they
        # are ignored until the hold clears, and shown next to it (`also`), so nobody takes the thread for one about to start.
        if mine:       # the user's own: stays in "needs you" (the page's rule), and is on the screen again at its review date
            e = Effective("needs", "hold", "expired:user" if until and now_s >= ts(until) else "user", "user", until,
                          str(h.get("at") or since), why)
        else:
            e = out("working", "hold", "orchestrator", "orchestrator", until, why, str(h.get("at") or ""))
        return replace(e, also=under(t))

    lim = t.get("limit") if isinstance(t.get("limit"), dict) else None
    if lim:
        rest = str(lim.get("rest") or "")
        began = ts(lim.get("at"))
        ends = min(ts(lim.get("until")), began + CLOCKS["rest-max"]) if began else ts(lim.get("until"))
        why = str(lim.get("why") or "") or ("the account's usage limit resets by itself" if not rest else REST_KINDS.get(rest, rest))
        # the resume loop runs every few seconds: a rest that is a minute past its time is already a fault
        return out("working", "rest", REST_KINDS.get(rest, rest) if rest else "usage-limit", "board",
                   _at(ends + 60) if ends else "", why, str(lim.get("at") or ""))

    sw = t.get("startWhen") if isinstance(t.get("startWhen"), dict) else None
    if sw:
        if sw.get("blocked"):
            return Effective("needs", "wait", "blocked", "user", "", str(sw.get("set") or since), str(sw.get("blocked")))
        until = _at(_conds_at(sw.get("conds"))) if _conds_at(sw.get("conds")) else _clock(sw.get("set"), CLOCKS["wait"], now_s)
        return out("working", "wait", "start-when", "board", until, str(sw.get("text") or "waits to start"), str(sw.get("set") or ""))

    wf = t.get("waitFor") if isinstance(t.get("waitFor"), dict) else None
    if wf:
        until = _at(_conds_at(wf.get("conds"))) if _conds_at(wf.get("conds")) else _clock(wf.get("set"), CLOCKS["wait"], now_s)
        return out("working", "wait", "wait", "board", until, str(wf.get("text") or "waits"), str(wf.get("set") or ""))

    if f.review_going:
        return out("working", "wait", "review", "board", _clock(since, CLOCKS["wait-review"], now_s),
                   "its review has not come back yet")

    ho = t.get("handoff") if isinstance(t.get("handoff"), dict) else None
    if ho:
        return out("working", "needs", "handoff", "orchestrator", _clock(ho.get("at"), CLOCKS["handoff"], now_s),
                   str(ho.get("item") or "an open item the orchestrator was given"), str(ho.get("at") or ""))

    sn = ts(t.get("snoozeUntil"))
    if sn > now_s:
        return Effective("working", "hold", "snooze", "user", _at(sn), since, "the user put it aside")

    p = t.get("parked") if isinstance(t.get("parked"), dict) else None
    if p and p.get("on") == "outside":
        return out("working", "wait", "outside", "orchestrator", _clock(p.get("at"), CLOCKS["park-outside"], now_s),
                   str(p.get("note") or "waits for something outside the thread"), str(p.get("at") or ""))
    if t.get("complete"):
        return Effective("needs", "needs", "accept", "user", "", since, "the goal looks reached: accept as done")
    if p:
        return Effective("needs", "needs", "park-" + str(p.get("on") or "you"), "user", "", str(p.get("at") or since),
                         str(p.get("note") or "not finished"))
    if t.get("status") == "need":
        asked = str(t.get("needs") or "").strip()
        return Effective("needs", "needs", "question" if asked and asked.lower() not in ("nothing", "none", "-") else "idle",
                         "user", "", since, asked or "nothing is going and nothing is asked")
    # "working" with no run, decision, summary or queued message: a moment between two steps, then a fault
    return out("working", "", "idle-working", "board", _clock(since, CLOCKS["idle-working"], now_s),
               "marked working, with nothing going in it")
