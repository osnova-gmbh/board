"""A thread on hold: nothing the board makes (the decision engine's continues, reviews, notices, a scheduled
check-in, the continue after a restart, the usage limit's resume) and no agent's message starts it. Only the user's own
message or an explicit release lifts it. The hold is set by POST /api/threads/hold (the orchestrator relaying the
user's order, or the page), or by an orchestrator's /api/send that carries stop_order: true: the board holds the thread
before the message is queued, so the thread's reply to it is never answered with a continue (11 Dec: threads told to
stop and move to the cloud were sent "resume" right after their reply, and kept running here). No message text is read
to guess an order: only the explicit call or flag sets a hold. Non-done held threads surface in the dedicated "paused"
tab unless actively snoozed, so stopped/held incomplete work stays visible without crowding "needs you" or "waiting"."""
import re
from typing import Any
from . import store
from .shapes import Message, Thread

RELEASE_LABEL = "continue here"
RELEASE_TEXT = "The hold is lifted: continue where you stopped."


# A hold reason that says the work is finished: such a hold is offered or done as "accept as done" when nothing is open.
FINISHED_WHY = re.compile(r"(?i)\b(?:finished|complete[d]?|done|merged|nothing\s+(?:is\s+)?(?:left|open|remaining|to\s+do)|"
                          r"left\s*:\s*nothing|no\s+(?:further|more|open)\s+work)\b")
NOT_FINISHED_WHY = re.compile(r"(?i)\b(?:not\s+(?:yet\s+)?(?:finished|done|merged|complete)|unfinished|unmerged|still\s+(?:open|"
                              r"running)|until|waiting|before|after)\b")


def says_finished(why: str | None) -> bool:
    """The reason of a hold says in plain words that the work is finished ("finished", "merged", "left: nothing")."""
    why = " ".join(str(why or "").split())
    return bool(FINISHED_WHY.search(why)) and not NOT_FINISHED_WHY.search(why)


def hold_of(t: Thread | dict[str, Any] | None) -> dict[str, Any] | None:
    h = (t or {}).get("hold")
    return h if isinstance(h, dict) else None


def drop_queued_non_user(tid: str, reason: str = "hold") -> int:
    """Drop queued non-user messages for tid (orchestrator, agent, or board-made), leaving the user's own queued
    messages intact. Returns how many were dropped. Under the lock."""
    dropped = 0
    for m in store.state["messages"]:
        if m["thread"] == tid and m["state"] == "queued" and not user_message(m):
            m["state"], m["dropped"] = "deleted", reason
            dropped += 1
    return dropped


def put(tid: str, t: Thread, why: str, by: str, stop: bool = False) -> int:
    """Hold the thread. Without stop, what already waits in its queue still runs (a last "commit and push" sent just
    before), and nothing new is added. With stop, messages waiting in its queue that are not the user's own (the
    orchestrator's, an agent's, the board's) go away, and the user's stay queued until the hold ends. Never puts a
    blocking hold on ORCH. Returns how many went. Under the lock."""
    if tid == "ORCH":
        lift(t, by)
        return drop_queued_non_user(tid, "stop-all" if stop else "hold") if stop else 0
    why = " ".join(str(why or "").split())[:200] or "on hold"
    store.invalidate_decision(t)
    t["hold"] = {"why": why, "by": by, "at": store.now(), "stop": bool(stop)}
    t.pop("deciding", None)
    dropped = drop_queued_non_user(tid, "hold") if stop else 0
    if tid not in store.procs and t.get("run") != "running":
        t["status"] = "need"
    t["needs"], t["complete"] = "", False
    t["options"] = [{"label": RELEASE_LABEL, "text": RELEASE_TEXT, "rec": False}]
    t["updated"] = store.now()
    return dropped


def lift(t: Thread, by: str) -> dict[str, Any] | None:
    """End the hold (the user's message, or a release). Returns the hold that ended. Under the lock."""
    h = t.pop("hold", None)
    if h and any(o.get("label") == RELEASE_LABEL for o in t.get("options") or []):
        t["options"] = [o for o in t["options"] if o.get("label") != RELEASE_LABEL]
    if h:
        t.pop("cloudCancel", None)
        t.pop("stoppedBy", None)
        t["updated"] = store.now()
    return h if isinstance(h, dict) else None


def user_message(m: Message | dict[str, Any]) -> bool:
    """A message the user wrote themselves (not the orchestrator's, an agent's or the board's)."""
    return m.get("principal") == "user" and not (m.get("by_orch") or m.get("from_agent") or m.get("auto") or m.get("review") or m.get("event"))


def log(tid: str, decision: str, h: dict[str, Any] | None, source: str, **extra: Any) -> None:
    store.log_decision({"thread": tid, "decision": decision, "source": source,
                        "reason": (h or {}).get("why", ""), **extra})


_HARD_WORDS = re.compile(r"(?i)(?<![a-z0-9])(customers?|kunden?|clients?|production|prod|live|websites?|web-?sites?)(?![a-z0-9])")


def hard_reason(t: Thread | dict[str, Any] | None) -> str:
    """Why a hold is never lifted by a bulk resume ("" when it may be): a hold the owner set, a stop order, or a thread
    on customer systems, production or a website (named in its folder, title, repository or hold reason, or one of the
    user's own production names, or a folder the user's never-touch list covers). A bulk "resume" lifts only the
    rest: the holds the board or a supervisor set for flow. One thread's own Resume button is the user's choice and
    is not limited by this."""
    h = hold_of(t)
    if not h or not t:
        return ""
    by = str(h.get("by") or "")
    if by == "user":
        return "owner hold"
    if h.get("stop"):
        return "stop order"
    return protected(t, str(h.get("why") or ""))


def protected(t: Thread | dict[str, Any], why: str = "") -> str:
    """Why work in this thread is never started in bulk ("" when it may be): it is on customer systems, production or
    a website (named in its folder, title, repository or `why`, or one of the user's own production names), or in a
    folder the user's never-touch list covers. When the policy can't be read, it counts as protected."""
    text = " ".join(str(x or "") for x in (t.get("title"), t.get("cwd"), t.get("repo"), why))
    if _HARD_WORDS.search(text):
        return "customer, production or website"
    try:
        from . import policy
        pol = policy.load()
        if policy.prod_name(text, pol) or policy.is_production_repo(str(t.get("repo") or ""), pol) \
                or policy.never_folder_holds(pol["never_touch"], str(t.get("cwd") or "")):
            return "production or protected folder"
    except Exception:
        return "unreadable policy"        # when unsure, the hold stays
    return ""
