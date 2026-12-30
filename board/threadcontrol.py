"""Thread control: one service for every thread, cloud and local (docs/thread-control.md).

start, stop, hold, release and re-dispatch a group of threads, and report what runs where. It adds no new way to run
anything: a start queues one message through threads.enqueue (a refused cloud launch waits in the launch queue of
cloud_runner.py), a stop is runs.stop_run under a stop hold (board/holds.py), and a re-dispatch is a stop followed by
one message once the old run has ended (tick, in the board's 10 s loop). Every op handles each thread once: a thread
that runs or has work queued gets no second turn, and a re-dispatched brief is keyed, so a repeat or a restart in the
middle never sends it twice. Work in a thread on customer systems, production or a website is never started here but
by the user; stopping and holding are always allowed.
"""
import copy
import hashlib
import json
import time
from typing import Any

from . import batches, cloud, cloudend, engines, holds, runs, store, threads, usage

STATES = ("running", "queued", "held")          # the three control states; "idle" and "done" are outside them
DEFAULT_START = "Continue where you stopped, check that it works, and report."
REDISPATCH_WHY = "re-dispatch: a corrected brief replaces this run"
QUEUE_STALE = 300.0                             # cloud_runner.QUEUE_STALE: an entry not beaten this long is a dead run's
OPS = ("report", "start", "stop", "hold", "release", "redispatch")


def select(body: dict[str, Any], *, every: bool = False) -> tuple[str, list[str]]:
    """The group a request names: `threads` (ids), `batch` or `repo`; with `every`, no group means every thread. ORCH
    is never part of a group. Returns (error, ids). Under the lock."""
    ids, bid = body.get("threads"), str(body.get("batch") or "")
    repo = str(body.get("repo") or "").strip().lower()
    named = sum(1 for x in (ids is not None, bool(bid), bool(repo)) if x)
    if named > 1:
        return ("name one group: threads, batch or repo", [])
    all_threads = store.state["threads"]
    if ids is not None:
        if not (isinstance(ids, list) and all(isinstance(x, str) for x in ids)):
            return ("threads must be a list of thread ids", [])
        unknown = [x for x in ids if x not in all_threads]
        if unknown:
            return (f"unknown thread: {', '.join(unknown[:5])}", [])
        picked = list(dict.fromkeys(ids))
    elif bid:
        picked = batches.members(bid)
    elif repo:
        picked = [k for k, t in all_threads.items() if t.get("cwd") and usage.repo_of(str(t["cwd"])).lower() == repo]
    elif every:
        picked = list(all_threads)
    else:
        return ("name a group: threads, batch or repo", [])
    return ("", [k for k in picked if k != "ORCH"])


def _launch_queue(now: float) -> dict[str, Any]:
    """The cloud launch queue as cloud_runner.py keeps it (read without its lock: a glance, never a claim)."""
    try:
        got = json.loads(cloud.launch_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        got = {}
    got = got if isinstance(got, dict) else {}
    raw = got.get("queue")
    q: dict[str, Any] = raw if isinstance(raw, dict) else {}
    live = {str(k): v for k, v in q.items() if isinstance(v, dict) and isinstance(v.get("seen"), (int, float))
            and now - float(v["seen"]) <= QUEUE_STALE}
    probe = float(got.get("probe_at") or 0)
    return {"queue": live, "held": bool(live) and got.get("paused", True) is not False,
            "waiting": sum(1 for v in live.values() if not v.get("out")),
            "next_probe_in": round(max(0.0, probe - now)) if live and probe else 0}


def _where(t: dict[str, Any]) -> str:
    return f"cloud:{cloud.provider(t)}" if t.get("cloud") else f"local:{usage.engine_of(t) or engines.CLAUDE}"


def _live(tid: str, t: dict[str, Any]) -> bool:
    return tid in store.procs or t.get("run") == "running"


def _queued_msgs(tid: str) -> list[dict[str, Any]]:
    return [m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "queued"]


def state_of(tid: str, t: dict[str, Any], queue: dict[str, Any]) -> tuple[str, str]:
    """(state, why) of one thread. Under the lock."""
    if t.get("status") == "done":
        return "done", ""
    entry = queue.get(tid) or {}
    pending = (t.get("control") or {}).get("pending")
    if _live(tid, t):
        if entry and not entry.get("out"):
            return "queued", "its cloud launch waits in the launch queue (the cloud is full)"
        if pending:
            return "queued", "a corrected brief goes in once this run has ended"
        return "running", ""
    h = holds.hold_of(t)
    if h and not (pending and h.get("control") == pending["key"]):
        return "held", f"held by {h.get('by') or 'someone'}: {h.get('why') or ''}".strip()
    if pending:
        return "queued", "a corrected brief goes in now"
    if _queued_msgs(tid):
        return "queued", "a message waits for a slot"
    return "idle", "nothing runs and nothing waits"


def report(ids: list[str] | None = None) -> dict[str, Any]:
    """Where every thread runs and in which state, the counts per state, and the launch queue. Takes the lock itself
    (the launch file is read before it)."""
    now = time.time()
    lq = _launch_queue(now)
    with store.lock:
        return _report(ids, lq)


def _report(ids: list[str] | None, lq: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for tid in (ids if ids is not None else [k for k in store.state["threads"] if k != "ORCH"]):
        t = store.state["threads"].get(tid)
        if t is None:
            continue
        state, why = state_of(tid, t, lq["queue"])
        entry = lq["queue"].get(tid)
        ahead = sum(1 for v in lq["queue"].values() if not v.get("out") and float(v.get("since") or 0) < entry["since"]) \
            if entry and not entry.get("out") and isinstance(entry.get("since"), (int, float)) else None
        pending = (t.get("control") or {}).get("pending")
        rows.append({"thread": tid, "title": t.get("title", ""), "where": _where(t), "state": state, "why": why,
                     "hold": copy.deepcopy(holds.hold_of(t)), **({"queue": ahead} if ahead is not None else {}),
                     **({"brief": {"key": pending["key"], "at": pending["at"], "by": pending["by"]}} if pending else {})})
    counts = {s: 0 for s in (*STATES, "idle", "done")}
    for r in rows:
        counts[r["state"]] += 1
    return {"threads": rows, "counts": counts,
            "launch": {k: lq[k] for k in ("held", "waiting", "next_probe_in")}}


def _log(tid: str, op: str, by: str, outcome: str, **extra: Any) -> None:
    store.log_decision({"thread": tid, "decision": f"control-{op}", "source": by, "outcome": outcome, **extra})


def stop_one(tid: str, why: str, by: str, *, force: bool = False) -> dict[str, Any]:
    """The one way a stop ends a thread's run: hold it with stop (what waits in its queue that is not the user's goes),
    clear all automatic retry/recovery loops, end its run the way the stop button does (and signal/mark remote cloud
    cancellation), and set an idle thread's row right.
    A thread that is done is not held, but a cloud session of it that went on gets the stop; ORCH is never held, only
    its runs end. A hold the user set stays theirs.
    Returns {"stopped": a run was ended, "dropped": queued messages dropped, "hold": the hold or None}. Sends no turn."""
    if tid == "ORCH":                    # never held: only its main and intake runs end
        if force:
            runs.stop_run(tid, by=by, force=True)
        else:
            runs.stop_run(tid, by=by) if by != "user" else runs.stop_run(tid)
        return {"stopped": True, "dropped": 0, "hold": None}
    running, dropped, loose, codex_cancel, run_id = False, 0, "", False, ""
    with store.lock:
        t = store.state["threads"].get(tid)
        done = t is not None and t.get("status") == "done"
        loose = cloudend.loose(tid, t) if t is not None else ""     # read before the hold replaces its row
        if t is not None and not done:
            running = _live(tid, t)
            runs._clear_stop_loops(t)
            old = holds.hold_of(t)
            if not old or not old.get("stop"):
                dropped = holds.put(tid, t, why, old["by"] if old and old.get("by") == "user" else by, stop=True)
                holds.log(tid, "hold", holds.hold_of(t), by, stopped=running, dropped=dropped)
            (t.get("control") or {}).pop("pending", None)      # a stop also ends a re-dispatch that waited
            if t.get("cloud"):
                prov = cloud.provider(t)
                run_id = str(t.get("runId") or "")
                t["cloudCancel"] = {"by": by, "at": store.now(), "run": run_id, "provider": prov}
                codex_cancel = prov == engines.CODEX
    if t is None or done:                # a done thread is not held; a cloud session that went on still gets the stop
        if loose:
            cloudend.start_send(tid, loose, by)
        return {"stopped": False, "dropped": 0, "hold": None}
    if running:
        if force:
            runs.stop_run(tid, by=by, force=True)
        else:
            runs.stop_run(tid, by=by) if by != "user" else runs.stop_run(tid)
    else:
        if loose:                        # no run going: a cloud session that outlived the last one gets the stop
            cloudend.start_send(tid, loose, by)
        if codex_cancel:
            from . import cloudturns
            cloudturns.mark_cancelled(tid, by=by, run_id=run_id)
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is not None and tid not in store.procs and t.get("run") == "running":
            t["run"] = "idle"
            t["status"] = "need"
        h = copy.deepcopy(holds.hold_of(t)) if t is not None else None
    return {"stopped": running, "dropped": dropped, "hold": h}


def _may_lift(h: dict[str, Any] | None, by: str) -> bool:
    return not (h and h.get("by") == "user" and by != "user")


def stop(ids: list[str], why: str, by: str, *, force: bool = False) -> dict[str, str]:
    out = {}
    for tid in ids:
        with store.lock:
            done = (store.state["threads"].get(tid) or {}).get("status") == "done"
        if done:
            out[tid] = "done"
            continue
        got = stop_one(tid, why, by, force=True) if force else stop_one(tid, why, by)
        out[tid] = "stopped" if got["stopped"] else "held"
        _log(tid, "stop", by, out[tid], dropped=got["dropped"])
    return out


def hold(ids: list[str], why: str, by: str) -> dict[str, str]:
    out = {}
    with store.lock:
        for tid in ids:
            t = store.state["threads"][tid]
            h = holds.hold_of(t)
            if t.get("status") == "done":
                out[tid] = "done"
            elif not _may_lift(h, by):
                out[tid] = "user-hold"
            else:
                if not h:
                    holds.put(tid, t, why, by)
                    holds.log(tid, "hold", holds.hold_of(t), by)
                out[tid] = "held"
    for tid, got in out.items():
        _log(tid, "hold", by, got)
    return out


def release(ids: list[str], by: str) -> dict[str, str]:
    out = {}
    with store.lock:
        for tid in ids:
            t = store.state["threads"][tid]
            h = holds.hold_of(t)
            if not h:
                out[tid] = "not-held"
            elif not _may_lift(h, by):
                out[tid] = "user-hold"
            else:
                holds.lift(t, by)
                holds.log(tid, "hold-released", h, by)
                out[tid] = "released"
    for tid, got in out.items():
        _log(tid, "release", by, got)
    return out


def _start_blocker(tid: str, t: dict[str, Any], by: str) -> str:
    """Why `start` leaves this thread as it is ("" when it may start). Under the lock."""
    if t.get("status") == "done":
        return "done"
    if _live(tid, t):
        return "running"
    if _queued_msgs(tid) or (t.get("control") or {}).get("pending"):
        return "queued"
    if not _may_lift(holds.hold_of(t), by):
        return "user-hold"
    if by != "user" and holds.protected(t):
        return "protected"
    if t.get("startWhen"):
        return "waits-to-start"
    return ""


def start(ids: list[str], text: str, by: str, flags: dict[str, Any]) -> dict[str, str]:
    """Send one turn to every thread of the group that has nothing going and nothing queued; a hold the caller may
    lift is lifted first. Each admission is checked again under the lock that appends the message, so two starts at
    once still make one turn."""
    out = {}
    for tid in ids:
        with store.lock:
            t = store.state["threads"][tid]
            why = _start_blocker(tid, t, by)
            lifted = None if why else holds.lift(t, by)
            if lifted:
                holds.log(tid, "hold-lifted", lifted, by)
        if why:
            out[tid] = why
            _log(tid, "start", by, why)
            continue

        def free(tid=tid, t=t):
            return store.state["threads"].get(tid) is t and not _start_blocker(tid, t, by)
        msg = threads.enqueue(tid, text or DEFAULT_START, eligible=free, control="start", **flags)
        if msg is None:
            out[tid] = "refused"
            with store.lock:                     # the board kept the message back: the hold it had stays
                if lifted and not holds.hold_of(t):
                    t["hold"] = lifted
        else:
            with store.lock:
                out[tid] = "started" if _live(tid, store.state["threads"][tid]) else "queued"
        _log(tid, "start", by, out[tid])
    store.save_and_push()
    return out


def brief_key(tid: str, brief: str, key: str = "") -> str:
    return key or hashlib.sha256(f"{tid}\n{' '.join(brief.split())}".encode()).hexdigest()[:16]


def redispatch(tid: str, brief: str, by: str, flags: dict[str, Any], key: str = "") -> str:
    """The corrected brief replaces what the thread was doing, as one turn in the same session: a run that goes is
    stopped and the thread held until it has ended (tick then sends the brief); an idle thread gets it now. The same
    brief (its key) is dispatched once, whatever is retried or restarted."""
    key = brief_key(tid, brief, key)
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is None or tid == "ORCH":
            return "unknown"
        ctl = t.setdefault("control", {})
        if key in (ctl.get("sent") or []) or (ctl.get("pending") or {}).get("key") == key:
            return "already"
        if t.get("status") == "done":
            return "done"
        h = holds.hold_of(t)
        if not _may_lift(h, by):
            return "user-hold"
        if by != "user" and holds.protected(t):
            return "protected"
        ctl["pending"] = {"key": key, "text": brief, "by": by, "at": store.now(), "flags": flags}
        running = _live(tid, t)
        if running:
            holds.put(tid, t, REDISPATCH_WHY, by, stop=True)
            t["hold"]["control"] = key          # the service's own hold: tick lifts it, nobody else needs to
            holds.log(tid, "hold", holds.hold_of(t), by, redispatch=key)
        elif h:
            holds.lift(t, by)                   # held by the caller's side: the brief is the caller's order to go on
            holds.log(tid, "hold-released", h, by, redispatch=key)
    _log(tid, "redispatch", by, "pending" if running else "delivering", key=key)
    store.save_and_push()
    if running:
        runs.stop_run(tid, by=by) if by != "user" else runs.stop_run(tid)
        return "pending"
    return "delivered" if deliver(tid) else "pending"


def deliver(tid: str) -> bool:
    """Send a thread's pending brief once its old run has ended. Its pending entry goes in the same step that appends
    the message (threads.enqueue's on_admit), so the state never holds both, or neither. True when it went."""
    with store.lock:
        t = store.state["threads"].get(tid)
        pending = ((t or {}).get("control") or {}).get("pending")
        if not t or not pending or _live(tid, t) or t.get("status") == "done":
            return False
        h = holds.hold_of(t)
        if h and h.get("control") == pending["key"]:
            holds.lift(t, pending["by"])
            holds.log(tid, "hold-released", h, pending["by"], redispatch=pending["key"])
        elif h:
            return False                         # someone else held it meanwhile: the brief waits for the release
        holds.drop_queued_non_user(tid, "redispatch")       # the old brief's follow-ups and the board's continues
        t.pop("cutOff", None)                    # the brief replaces the continue a restart would send
        key, text, flags = pending["key"], pending["text"], dict(pending.get("flags") or {})

    def still(tid=tid, t=t, key=key):
        p = ((t.get("control") or {}).get("pending") or {})
        return store.state["threads"].get(tid) is t and p.get("key") == key and not _live(tid, t)

    def taken(t=t, key=key):
        ctl = t["control"]
        ctl.pop("pending", None)
        ctl["sent"] = ([k for k in ctl.get("sent") or [] if k != key] + [key])[-20:]
    msg = threads.enqueue(tid, text, eligible=still, on_admit=taken, control="redispatch", controlKey=key, **flags)
    if msg is None:
        # the board kept it back (the thread waits to start, its question is the user's, ...): the brief is not
        # tried every round; the thread is held with the reason, and the caller sees it in the report
        with store.lock:
            if store.state["threads"].get(tid) is t and (t.get("control") or {}).get("pending", {}).get("key") == key:
                t["control"].pop("pending", None)
                if not holds.hold_of(t):
                    holds.put(tid, t, "re-dispatch not sent: the board kept the brief back; send it again", pending["by"])
        store.save_and_push()
    _log(tid, "redispatch", pending["by"], "delivered" if msg else "kept", key=key)
    return msg is not None


def tick() -> list[str]:
    """The board's loop: briefs whose old run has ended go in now (also the ones a restart left pending)."""
    with store.lock:
        due = [tid for tid, t in store.state["threads"].items()
               if (t.get("control") or {}).get("pending") and not _live(tid, t) and t.get("status") != "done"]
    return [tid for tid in due if deliver(tid)]
