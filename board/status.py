"""Where a thread stands: whether a message is still its latest turn, moving it to "needs you", its original task,
its fallback buttons."""
import time
from typing import Any, cast
from . import store, textrules
from .shapes import Thread, Message, Option

def read_only_probe(t: Thread) -> bool:
    return t.get("kind") == "probe" and not t.get("probeScratch")


LATER_TURN = ("queued", "running", "answered", "stopped", "failed")


def is_latest(tid: str, msg: Message) -> bool:
    """msg is still the thread's latest turn: no other run is going and nothing newer was sent to the thread (a review
    runs in a thread of its own and doesn't count). Called under the lock."""
    if tid in store.procs:
        return False
    seen = False
    for m in store.state["messages"]:
        if m is msg or (msg.get("id") and m.get("id") == msg.get("id")):
            seen = True
        elif seen and m["thread"] == tid and not m.get("review") and m.get("state") in LATER_TURN:
            return False
    return True


def show_need(tid: str, t: Thread, msg: Message, check_latest: bool = True) -> bool:
    """Put the thread in "needs you" for msg's answer. Nothing changes when a newer turn has started (a late decision or
    summary for an older answer); while the answer's summary is still being written the thread stays "working" and
    moves to "needs you" when it lands (summary_landed). Called under the lock."""
    if check_latest and not is_latest(tid, msg):
        return False
    if msg.get("summarizing"):
        t["status"], t["needAfterSummary"] = "working", msg.get("id")
    else:
        t["status"] = "need"
        t.pop("needAfterSummary", None)
    return True


def park(tid: str, t: Thread, msg: Message, note: str = "", check_latest: bool = True,
         ground: dict[str, str] | None = None) -> bool:
    """Not finished, and nothing is needed from the user right now: the thread waits outside "needs you", with no
    question and no "accept as done". Its buttons stay, none of them recommended; the next run takes the mark off.
    The ground says why it may wait: on whom ("you": their own words or their no on a card; "outside": something
    outside the thread; "report": only its agent's report still lists something) and the reason in plain words.
    Nothing changes when a newer turn has started. Called under the lock."""
    if not show_need(tid, t, msg, check_latest):
        return False
    t["complete"] = False
    t["needs"] = ""
    t["parked"] = {"note": textrules.short(note, 240), "at": store.now()}
    if ground and ground.get("on"):
        t["parked"].update(on=ground["on"], why=textrules.short(ground.get("why"), 240))
    for o in t.get("options") or []:
        o["rec"] = False
    return True


def first_task(tid: str) -> str:
    """The thread's original task: its first message (what it was started to do), cut to a readable size."""
    # in a review thread the review request itself is the task; elsewhere a review run is never the task
    rv = (store.state["threads"].get(tid) or {}).get("kind") == "review"
    m = next((m for m in store.state["messages"] if m["thread"] == tid and (rv or not m.get("review"))), None)
    return textrules.short(m["text"], 3000) if m else ""


def fallback_options(t: Thread, stamp: str | None = None) -> list[Option]:
    """A waiting thread always gets buttons: its agent's own next steps, else continue / where are you."""
    stamp = stamp or time.strftime("%H:%M")
    own: list[dict[str, Any]] = [dict(o, rec=False) for o in (t.get("options") or []) if o.get("label") != "allow for this thread"][:2]
    base: list[dict[str, Any]] = [{"label": "continue with LEFT", "rec": False,
             "text": f"Do the next item from your LEFT line now, check it works, and report ({stamp})."},
            {"label": "where are you?", "rec": False,
             "text": f"Don't continue yet ({stamp}). In 3 short lines: what is finished, what is left, and what blocks you."}]
    out = (own + base)[:3]
    out[0]["rec"] = True
    return cast(list[Option], out)
