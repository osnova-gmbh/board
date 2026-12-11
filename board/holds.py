"""A thread on hold: nothing the board makes (the decision engine's continues, reviews, notices, a scheduled
check-in, the continue after a restart, the usage limit's resume) and no agent's message starts it. Only the user's own
message or an explicit release lifts it. The hold is set by POST /api/threads/hold (the orchestrator relaying the
user's order, or the page), or by the board itself when a thread's run answered a stop order: an order to stop is the
user's, and its reply is never answered with a continue (11 Dec: threads told to stop and move to the cloud were sent
"resume" right after their reply, and kept running here)."""
import re
from typing import Any
from . import store, textrules
from .shapes import Message, Thread

# an order to stop: "Stop now.", "Do only this, then end", "stop working", "move this task to the cloud". Not when it is
# denied just before ("don't stop now") or names a thing ("the stop button", "make the app run in the cloud")
STOP_ORDER = re.compile(
    r"(?i)(?<!n't )(?<!not )(?<!never )\b(?:"
    r"stop (?:now|here|there|working|all work|this (?:thread|task|run|work))\b"
    r"|(?:then|and) (?:end|stop)\s*(?:here|there|this thread|the thread)?\s*(?:[.:;!]|$)"
    r"|end (?:this thread|here)\b"
    r"|(?:run|move[sd]?|moving|continue[sd]?) (?:this|the) (?:task|thread|work) (?:in|to) (?:a |the )?cloud\b"
    r"|cloud sessions?\b|claude --cloud\b)")
CLOUD = re.compile(r"(?i)\bcloud\b")
RELEASE_LABEL = "continue here"
RELEASE_TEXT = "The hold is lifted: continue where you stopped."


def hold_of(t: Thread | dict[str, Any] | None) -> dict[str, Any] | None:
    h = (t or {}).get("hold")
    return h if isinstance(h, dict) else None


def stop_order(msg: Message | dict[str, Any] | None) -> bool:
    """msg is an order to stop: the user's own message, or the orchestrator's (or another agent's) relaying one. A
    message the board itself made (the decision engine's instruction, a review, an event) is never one: its "then stop
    and report" is how the engine words a step."""
    if not msg or msg.get("by_orch") or msg.get("auto") or msg.get("review") or msg.get("event"):
        return False
    return bool(STOP_ORDER.search(str(msg.get("text") or "")))


def why_of(text: str) -> str:
    """The row's line for a hold the board set from a stop order."""
    if CLOUD.search(text or ""):
        return "moved to the cloud"
    return "stopped on order: " + textrules.short(" ".join(str(text or "").split()), 120)


def put(tid: str, t: Thread, why: str, by: str, stop: bool = False) -> int:
    """Hold the thread. Without stop, what already waits in its queue still runs (a last "commit and push" sent just
    before), and nothing new is added. With stop, messages waiting in its queue that are not the user's own (the
    orchestrator's, an agent's, the board's) go away, and the user's stay queued until the hold ends. Returns how many
    went. Under the lock."""
    why = " ".join(str(why or "").split())[:200] or "on hold"
    t["hold"] = {"why": why, "by": by, "at": store.now(), "stop": bool(stop)}
    t.pop("deciding", None)
    dropped = 0
    if stop:
        for m in store.state["messages"]:
            if m["thread"] == tid and m["state"] == "queued" and not user_message(m):
                m["state"], m["dropped"] = "deleted", "hold"
                dropped += 1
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
        t["updated"] = store.now()
    return h if isinstance(h, dict) else None


def user_message(m: Message | dict[str, Any]) -> bool:
    """A message the user wrote themselves (not the orchestrator's, an agent's or the board's)."""
    return not (m.get("by_orch") or m.get("from_agent") or m.get("auto") or m.get("review") or m.get("event"))


def log(tid: str, decision: str, h: dict[str, Any] | None, source: str, **extra: Any) -> None:
    store.log_decision({"thread": tid, "decision": decision, "source": source,
                        "reason": (h or {}).get("why", ""), **extra})
