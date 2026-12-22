"""Threads an older board left in needs-you after an outage: looked at once more, on start.

Before the outage wait (continuity.wait_out) and the fallbacks for a given-up handoff and Antigravity's environment cap,
such threads went to needs-you and nothing looked at them again (19 Dec: ~170). recover() gives each the handling the
live path now applies, once:

  handoff   needs "The orchestrator left this handoff unresolved after three review rounds…"  → the next engine of the
            user's order takes it over (continuity.failover, kind handoff)
  capacity  its last answer or error, or its needs, names Antigravity's running-environment limit → kind capacity
            failover (the chain spent: the outage wait)
  cloud     needs "Cloud request unresolved…" on a Codex cloud thread whose cloud-request guard is no longer active (it was
            retired, or never held) → the next cloud engine, as for a lost session. An active guard is left alone; this
            never retires one
  outage    needs "Blocked on external outage/limit", or the last run ended on a limit, a spent quota, a sign-in or a
            lost session (or the old one-pass budget said so) → the outage wait: the same message starts again once an
            engine of the order is in (limits.resume_due)

Held, snoozed, closed, running, already waiting or other threads are not touched. The caps stay (the one-pass budget,
continuity.RESUMES_MAX). Every handled thread gets "parkedRecovered" and a decision "parked-recovered" (source rule), so a
second start changes nothing. Cloud availability is probed outside store.lock."""
import re
from typing import Any
from . import cloud, cloudturns, comeback, continuity, engines, holds, store
from .shapes import Message, Thread

MARK = "parkedRecovered"
HANDOFF_ASK = "The orchestrator left this handoff unresolved after three review rounds"
BLOCKED = "Blocked on external outage/limit"
CLOUD_WAIT = cloudturns.WAIT.split(":", 1)[0]          # "Cloud request unresolved"
CAPACITY = next(sig for kind, sig in continuity.SIGNATURES[engines.ANTIGRAVITY] if kind == "capacity")
# the old one-pass budget's question named the last ending in continuity.WHY's words
OUTAGE_WORDS = {continuity.WHY[k]: k for k in continuity.OUTAGES}


def _last(tid: str) -> Message | None:
    return next((m for m in reversed(store.state["messages"]) if m.get("thread") == tid and m.get("state") != "deleted"
                 and not m.get("review")), None)


def _eligible(tid: str, t: Thread) -> bool:
    return (tid != "ORCH" and isinstance(t, dict) and t.get("status") == "need" and not t.get(MARK) and not t.get("handoff")
            and t.get("kind") not in ("probe", "review") and t.get("run") != "running" and tid not in store.procs
            and not t.get("deciding") and not t.get("held") and not holds.hold_of(t) and not isinstance(t.get("limit"), dict)
            and not t.get("startWhen") and not t.get("waitFor") and store.ts(t.get("snoozeUntil")) <= store.ts(store.now()))


def _texts(t: Thread, msg: Message | None) -> list[str]:
    ld = t.get("lastDecision") if isinstance(t.get("lastDecision"), dict) else {}
    ce = t.get("chainExhausted") if isinstance(t.get("chainExhausted"), dict) else {}
    return [str(x or "") for x in (t.get("needs"), (ld or {}).get("reason"), (ce or {}).get("why"),
                                   (msg or {}).get("answer"))]


def classify(tid: str, t: Thread) -> tuple[str, str]:
    """(which old ending, the outage kind) for a thread the pass may take; ('', '') for one it leaves alone. Under the
    lock (reads the run's log tail, no subprocess)."""
    if not _eligible(tid, t):
        return "", ""
    msg = _last(tid)
    needs = str(t.get("needs") or "")
    if needs.startswith(HANDOFF_ASK):
        return "handoff", continuity.GAVE_UP
    chain = t.get("chainExhausted")
    if (msg and msg.get("state") == "failed" and msg.get("account") == "model"
            and isinstance(chain, dict) and chain.get("msg") == msg.get("id")
            and needs.endswith("Retry it, or move it to done?")):
        return "exhausted", "model"
    texts = _texts(t, msg)
    if continuity.engine_of(t) == engines.ANTIGRAVITY or "running-environment limit" in " ".join(texts):
        if any(CAPACITY.search(x) for x in texts + continuity.log_errors(t.get("log"))):
            return "capacity", "capacity"
    if needs.startswith(CLOUD_WAIT) and t.get("cloud") and cloud.provider(t) == engines.CODEX:
        return "cloud", continuity.SESSION
    kind = ""
    if msg and msg.get("account") in continuity.OUTAGES:
        kind = str(msg["account"])
    elif msg and msg.get("limit"):
        kind = "limit"
    else:
        ce = str((t.get("chainExhausted") or {}).get("why") or "") if isinstance(t.get("chainExhausted"), dict) else ""
        m = re.search(r"the last with (.+?) on \S+$", ce)
        kind = OUTAGE_WORDS.get(m.group(1), "") if m else OUTAGE_WORDS.get(ce.split(" on ", 1)[0], "")
        if not kind and any(BLOCKED in x for x in texts[:2]):
            kind = "limit"
    return ("outage", kind) if kind else ("", "")


def _recover_one(tid: str, t: Thread, ending: str, kind: str, ready: frozenset[str] | None) -> str:
    """What the pass did ('' when it left the thread alone). Under the lock."""
    msg = _last(tid)
    if not msg or msg.get("state") not in ("failed", "answered", "stopped"):
        return ""
    eng = continuity.engine_of(t)
    if t.get("cloud") and ready is None:
        return ""                                    # no probe: never probe under the lock
    if kind in continuity.KINDS and comeback.awaited(eng):
        return ""                                    # an old mark from before this start: the probe answers first
    if ending == "cloud" and cloudturns.reason(tid, t, str(msg.get("id") or "")):
        return ""                                    # the guard still holds: the remote turn may still be running
    if ending == "exhausted" or (ending == "outage" and msg.get("state") == "failed"
                                 and continuity.resumes(t) >= continuity.RESUMES_MAX):
        t.pop("chainExhausted", None)
        continuity.exhaust(tid, t, msg, f"The previous engine order failed on {eng}", kind)
        return "handoff"
    if ending == "outage":
        if msg.get("state") != "failed":
            return ""
        t.pop("chainExhausted", None)
        continuity.wait_out(tid, t, msg, f"the last run ended at its {continuity.WHY.get(kind, 'usage limit')} on {eng}",
                            kind, floor_secs=0)
        return "outage-wait"
    t.pop("chainExhausted", None)
    before = len(t.get("failovers") or [])
    moved = continuity.failover(tid, t, msg, {"engine": eng, "kind": kind, "when": "", "until": ""},
                                available_cloud=ready)
    if moved:
        t.pop("handoff", None)
        t.pop("parked", None)
        t["status"], t["updated"] = "working", store.now()
        return f"moved to {t.get('engine')}"
    if isinstance(t.get("limit"), dict) and t["limit"].get("outage"):
        return "outage-wait"                         # the one-pass budget was spent: it waits for an engine instead
    if t.get("handoff"):
        return "handoff"
    if kind in continuity.OUTAGES and len(t.get("failovers") or []) == before and continuity.resumes(t) < continuity.RESUMES_MAX:
        continuity.wait_out(tid, t, msg, f"{continuity.WHY.get(kind, kind)} on {eng}, and no other engine of the order "
                                         "is in now", kind, floor_secs=0)
        return "outage-wait"
    return ""


def recover(probe: bool = True, start: bool = True) -> list[str]:
    """The pass (on board start; safe to repeat). Returns the threads it handled. probe=False leaves cloud threads for a
    later pass (the probe runs CLIs: app.main runs this first without it, before the board's watches, then with it in
    the background). start=False leaves the moved threads' queued messages to the queue sweep."""
    with store.lock:
        found = {tid: classify(tid, t) for tid, t in store.state["threads"].items()}
        found = {tid: v for tid, v in found.items() if v[0]}
        need_probe = probe and any(store.state["threads"][tid].get("cloud") for tid in found)
    if not found:
        return []
    ready = cloud.available_providers() if need_probe else (frozenset() if probe else None)   # (outside the lock)
    handled: list[tuple[str, Any]] = []
    with store.lock:
        for tid, (ending, kind) in found.items():
            t = store.state["threads"].get(tid)
            if not t or classify(tid, t) != (ending, kind):
                continue                             # something changed meanwhile
            was = t.get("engine")
            did = _recover_one(tid, t, ending, kind, ready)
            if not did:
                continue
            t[MARK] = {"at": store.now(), "ending": ending, "did": did}
            msg = _last(tid)
            store.log_decision({"thread": tid, "decision": "parked-recovered", "source": "rule", "ending": ending,
                                "kind": kind, "from": was, "to": t.get("engine"), "did": did,
                                "reason": f"left in needs-you by an older board ({ending}): {did}",
                                "inputs": {"run": (msg or {}).get("id")}})
            handled.append((tid, msg if did.startswith("moved") else None))
    if not handled:
        return []
    store.save_and_push()
    from . import limits, runs
    limits.flush_rest_events()
    for tid, msg in handled if start else ():
        if msg is not None and msg.get("state") == "queued":
            runs.start_run(tid, msg)
    return [tid for tid, _ in handled]
