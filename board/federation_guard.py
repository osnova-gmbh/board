"""The direction rule of federation (G7): a message that arrives from another board never starts a run on this
board's machine without a click here.

A federated thread.send is stored as a queued message marked untrusted_remote. Every local run starts through
runs.start_run, which asks hold() first: such a message waits, on a thread that does not run in the cloud, until the
owner clicks (POST /api/threads/federation-run, release()). A cloud thread's run is not on this machine, so it starts.
Nothing here starts a run by itself; release() hands the message back to runs.start_run, as any queued message goes.
"""
from __future__ import annotations

from typing import Any

from . import store, textrules


def is_remote(msg: dict[str, Any]) -> bool:
    return bool(msg.get("untrusted_remote")) and not msg.get("federationReleasedBy")


def waits(tid: str, msg: dict[str, Any]) -> bool:
    """Whether msg waits for the owner's click (call with the lock): the queue sweep and the next-queued pick skip it,
    so it neither fails after its tries nor blocks the owner's own messages behind it."""
    if not is_remote(msg):
        return False
    return tid == "ORCH" or not (store.state["threads"].get(tid) or {}).get("cloud")


def hold(tid: str, msg: dict[str, Any]) -> bool:
    """True when msg must not start a local run now. Records the wait once, on the message and on the thread's row."""
    with store.lock:
        if not is_remote(msg):
            return False
        t = store.state["threads"].get(tid) or {}
        if not waits(tid, msg):
            return False                              # a cloud run is not a run on this machine
        first = not msg.get("federationHeld")
        if tid == "ORCH":
            msg.update(state="deleted", answer="not run: a message from another board never reaches the orchestrator",
                       answeredAt=store.now())
        else:
            msg["federationHeld"] = True
            t["federationHeld"] = True                # the page shows "run it here" on the thread's card
            if first and not t.get("needs"):
                t["needs"] = "a message from another board waits: click to run it on this machine"
    if first:
        store.log_decision({"thread": tid, "decision": "federation-run-held", "source": "rule",
                            "message": textrules.short(msg.get("text"), 200),
                            "reason": ("a message from another board never reaches the orchestrator" if tid == "ORCH" else
                                       "it came through federation: no local run starts without a click here")})
        store.save_and_push()
    return True


def release(tid: str) -> list[dict[str, Any]]:
    """The owner's click: the thread's held federated messages may start. Returns them; the caller starts the first."""
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or tid == "ORCH":
            return []
        held = [m for m in store.state["messages"]
                if m.get("thread") == tid and m.get("state") == "queued" and is_remote(m)]
        for m in held:
            m["federationReleasedBy"] = "user"
            m.pop("federationHeld", None)
        if held:
            t.pop("federationHeld", None)
        if held and str(t.get("needs") or "").startswith("a message from another board waits"):
            t["needs"] = ""
    for m in held:
        store.log_decision({"thread": tid, "decision": "federation-run-released", "source": "user",
                            "message": textrules.short(m.get("text"), 200)})
    return held
