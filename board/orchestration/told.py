"""What the orchestrator was already told, whichever of the board's drivers told it.

Three drivers send the orchestrator the same kind of thing: the engine's events ("T5 asks you", "T5 complete"), the
review round (every 15 minutes: what needs attention) and the CI watch (red main, red pull requests). Each kept its own
memory of what it had sent, none looked at the others': on 12 and 13 Dec the same thread went to the orchestrator
twice within half an hour in 78 pairs of an event and a round (one thread four times in an hour), and each of them
cost a run.

Each driver now writes here what it sent (the thread, or "CI <repo>", and what that thing looked like then) and asks
here before it sends: when another driver told the orchestrator about the same thing within TTL, the thing has not
changed since, and that message got a usable answer, the second driver leaves it out. A thread that moved on (it asks
something else, runs, is answered, closes) has another signature and goes out again. A message that got no usable
answer (its run failed, was stopped, ended at the usage limit) covers nothing.
"""
import time
from typing import Any
from .. import store

TTL = 2 * 3600            # what was told is not told again by another driver within this long, while unchanged
KEEP = 24 * 3600          # entries older than this are dropped


def box() -> dict[str, Any]:
    b = store.state.get("orchTold")
    if not isinstance(b, dict):
        b = store.state["orchTold"] = {}
    return b


def thread_sig(tid: str) -> str:
    """What a thread looks like to the orchestrator: its status, its NEEDS line and its latest message. Under the lock."""
    t = store.state["threads"].get(tid) or {}
    last = next((m["id"] for m in reversed(store.state["messages"])
                 if m.get("thread") == tid and not m.get("review") and m.get("state") != "deleted"), "")
    return "|".join((str(t.get("status") or ""), str(t.get("needs") or ""), str(last)))


def usable(mid: Any) -> bool:
    """The message to ORCH is still on its way or got a usable answer. False when its run failed, was stopped or
    deleted, or answered with nothing but an error or a usage-limit notice. Under the lock."""
    if not mid:
        return True                                  # no message id kept: nothing to doubt
    m = next((x for x in reversed(store.state["messages"]) if x.get("id") == mid), None)
    if m is None or m.get("state") in ("queued", "running", "steered", "steering", "intake", "merged"):
        return True                                  # pruned from the list, or ORCH has not answered yet
    if m.get("state") != "answered":
        return False
    from .. import limits                             # (here: limits imports modules that import this one)
    ans = str(m.get("answer") or "").strip()
    return bool(ans) and not limits.notice(ans) and not ans.startswith("the run ended with an error:")


def note(key: str, sig: str, via: str, msg_id: str = "", now_s: float | None = None) -> None:
    """Driver `via` told the orchestrator about `key` (a thread id, or "CI <key>") as it looked (sig). Under the lock."""
    now_s = time.time() if now_s is None else now_s
    b = box()
    for k in [k for k, v in b.items() if not isinstance(v, dict) or now_s - float(v.get("at") or 0) > KEEP]:
        del b[k]
    b[key] = {"via": via, "sig": sig, "at": now_s, "msg": msg_id}


def covered(key: str, sig: str, via: str, now_s: float | None = None) -> dict[str, Any] | None:
    """The entry of ANOTHER driver that already told the orchestrator about key, unchanged and usefully answered; else
    None. Under the lock."""
    now_s = time.time() if now_s is None else now_s
    e = box().get(key)
    if not isinstance(e, dict) or e.get("via") == via or e.get("sig") != sig:
        return None
    if now_s - float(e.get("at") or 0) > TTL or not usable(e.get("msg")):
        return None
    return e
