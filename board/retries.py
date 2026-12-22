"""One durable retry record on the thread. Mutate under store.lock.

A crash, failed launch, silent turn and restart all spend the same run budget.
Independent pending work (e.g. a PR awaiting repair while a run fails) must
survive a change of activity. Keep its counts here too. Existing dated queue
entries remain the delivery mechanism and seed boards upgraded mid-wait.
"""
import time
from typing import Any
from .shapes import Thread


def state(t: Thread) -> dict[str, Any]:
    return t.setdefault("retry", {"counts": {}, "attempts": 0, "lastFailure": "", "nextTry": ""})


def count(t: Thread, scope: str, seed: int = 0) -> int:
    return max(seed, int(t.get("retry", {}).get("counts", {}).get(scope, 0)))


def record(t: Thread, scope: str, failure: str, attempts: int, due: str = "") -> dict[str, Any]:
    r = state(t)
    r["counts"][scope] = attempts
    r.update(scope=scope, attempts=attempts, lastFailure=failure, nextTry=due)
    return r


def reset(t: Thread, scope: str) -> None:
    r = t.get("retry")
    if not r:
        return
    r["counts"].pop(scope, None)
    if scope == "relay":
        r.pop("relay", None)
    if r.get("scope") == scope:
        r.update(attempts=0, nextTry="", scope="")
    if r.get("exhausted") == scope:
        r.pop("exhausted")


def exhaust(tid, t, msg, scope, failure, attempts, item, reason):
    """Claim the handoff before emitting it, even if a later observer gives a different reason."""
    from . import limits
    previous = state(t).get("exhausted")
    if previous and t.get("handoff") and (t["handoff"].get("msg") == msg.get("id") or previous == scope):
        return
    r = record(t, scope, failure, attempts)
    r["exhausted"] = scope
    t.pop("autoContinue", None)
    t.pop("limit", None)
    limits.handoff(tid, t, msg, item, reason, from_agent=False)


def run_count(t, msg):
    return count(t, "run", max(int(msg.get(k) or 0) for k in ("retryTry", "autoRetry")))


def schedule_run(t, msg, failure, waits, floor=0.0):
    """Reserve one continuation or return an empty deadline at the cap."""
    from . import limits
    attempt = run_count(t, msg) + 1
    if attempt > len(waits):
        return attempt, ""
    due = limits._stamp(max(time.time() + waits[attempt - 1], floor))
    record(t, "run", failure, attempt, due)
    return attempt, due
