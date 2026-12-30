"""Owner instructions and native Codex pre-submission refusals. Called under store.lock."""
import re
import time

from . import cloudturns, holds, store, textrules
from .engines.caps import CODEX

WAIT = "Queued · waiting for remote turn"
REFUSAL = "Error: remote thread already has an active turn"
OBSERVE_SECONDS = 120


def owner(m):
    return holds.user_message(m) and not (m.get("compact") or m.get("from_thread") or m.get("from_orch"))


def answers_question(t, m):
    """The user's own message that answers the question its cloud task waits on (t["cloudPaused"]): one written
    after it. What waited in the thread's queue when the question came (beforeQuestion) goes after that answer."""
    paused = t.get("cloudPaused")
    return owner(m) and not (paused and m.get("beforeQuestion") == paused)


def question_waits_again(t, m):
    """Under the lock: the user's answer to its cloud task's question (cloudAnswer: it ended the pause) failed before
    it went, so the question waits for their written answer again, and what waited from before it stays behind it.
    An answer that ran once (startedAt) and was queued again is past its question: nothing comes back for it."""
    asked = m.pop("cloudAnswer", None)
    if asked and not m.get("startedAt") and not t.get("cloudPaused"):
        t["cloudPaused"] = asked


def waiting(o):
    """The message waits for its run: in the thread's queue, or held by the orchestrator's side lane (intake), which
    takes messages only while its main run goes, so before any question that run asks (one it gives back is queued
    again). A merged message waits with the one it went into until that is settled (answeredAt); then it is history."""
    state = o.get("state")
    return state in ("queued", "steering", "intake") or (state == "merged" and not o.get("answeredAt"))


def mark_before_question(tid, question_id):
    """Under the lock, as the thread's cloud task asks question_id: what waits for its run (waiting) was written
    before it."""
    for o in store.state["messages"]:
        if o.get("thread") == tid and o.get("id") != question_id and waiting(o):
            o["beforeQuestion"] = question_id


def mark_before_questions_at_start():
    """At startup, under the lock: a question asked before the board marked the queue (mark_before_question) has what
    waited from before it marked by the time each came, strictly before the question's own; what came in that second
    or later is taken as the user's answer. Returns the ids it marked."""
    marked = []
    for tid, t in store.state["threads"].items():
        asked_id = t.get("cloudPaused")
        asked = next((m for m in store.state["messages"] if asked_id and m.get("id") == asked_id), None)
        cut = store.ts((asked or {}).get("answeredAt"))
        if not cut:
            continue
        for o in store.state["messages"]:
            if (o.get("thread") == tid and o is not asked and waiting(o)
                    and "beforeQuestion" not in o and 0 < store.ts(o.get("at")) < cut):
                o["beforeQuestion"] = asked_id
                marked.append(o["id"])
    return marked


def pending(tid, messages=None):
    """An instruction of the user's own to the thread is not delivered yet. messages: a list holding all of the
    thread's messages, in order (the whole state's by default)."""
    answered = set()
    for m in reversed(store.state["messages"] if messages is None else messages):
        if m.get("thread") != tid or m.get("dropped"):
            continue
        key = (m.get("text"), repr(m.get("attachments")))
        if m.get("state") == "answered":
            answered.add(key)
        elif owner(m) and (m.get("state") in ("queued", "running", "steering", "steered", "pending", "intake")
                           or (m.get("state") == "failed" and not m.get("cloudInput") and key not in answered)):
            return True
    return False


def dismiss(tid, *, release_guard=True):
    """User moved tid to done: dismiss pending/undelivered owner instructions and clear any non-running guard."""
    for m in store.state["messages"]:
        if m.get("thread") != tid or m.get("dropped") or not owner(m):
            continue
        if m.get("state") in ("queued", "running", "steering", "steered", "pending", "intake", "failed"):
            m["dropped"] = True
            if not store.message_finished(m):
                for field in ("remoteWait", "blockingTurn", "alerted"):
                    m.pop(field, None)
                if m.get("state") in ("queued", "pending", "intake"):
                    m["state"] = "stopped"
    t = store.state["threads"].get(tid) or {}
    t.pop("undelivered", None)
    if str(t.get("needs") or "").startswith(("Undelivered instruction", WAIT, cloudturns.WAIT)):
        t["needs"] = ""
    guard_job = (tid, str(t.get("runId") or "done")) if tid not in store.procs else None
    if release_guard and guard_job is not None:
        release_dismissed_guard(*guard_job)
    return guard_job


def release_dismissed_guard(tid, run_id="done", *, require_done=False):
    """Archive a non-running cloud guard on user Done. Runs DB I/O outside store.lock."""
    path = cloudturns.guard(tid)
    if not cloudturns.has_guard(path):
        return False
    try:
        expected_version = cloudturns.guard_version(path)
    except (OSError, ValueError):
        return False
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        if tid in store.procs or t.get("run") == "running":
            return False
        if require_done and t.get("status") != "done":
            return False
        if run_id and run_id != "done" and t.get("runId") and t.get("runId") != run_id:
            return False
    expected_run = run_id if run_id and run_id != "done" else None
    return cloudturns.release_guard(
        tid, run_id or "done", state="dismissed", reason="user-done",
        expected_run=expected_run, expected_version=expected_version,
    )


def _matches_message(record, msg):
    rid = record.get("message")
    return bool(rid and rid in (msg.get("id"), msg.get("supersedes"), msg.get("deliveryId")))


def backfill():
    """Recover refused cut-off messages, clear retired remoteWait markers, and surface undelivered owner instructions.
    Performs SQLite runs reads outside store.lock when called unlocked."""
    cutoff_checks = []
    retire_checks = []
    with store.lock:
        for m in reversed(store.state["messages"]):
            tid = m["thread"]
            thread = store.state["threads"].get(tid) or {}
            if thread.get("cutOff") == m.get("id") and m.get("answer") == store.CUT_OFF_ANSWER:
                cutoff_checks.append((m, tid, dict(thread), dict(m)))
            if m.get("remoteWait") and not store.message_finished(m):
                retire_checks.append((m, tid, str(thread.get("runId") or "")))
    rejected_map = {}
    for m, tid, t_snap, m_snap in cutoff_checks:
        rec = rejected(tid, t_snap, m_snap)
        if rec:
            rejected_map[id(m)] = rec
    retired_ids = set()
    for m, tid, run_id in retire_checks:
        g = cloudturns.guard(tid)
        if not cloudturns.has_guard(g) and cloudturns.retired(g, run_id):
            retired_ids.add(id(m))
    answered = set()
    lost: dict[str, list[str]] = {}
    excerpt = {}
    with store.lock:
        for m in list(reversed(store.state["messages"])):
            tid = m["thread"]
            thread = store.state["threads"].get(tid) or {}
            rec = rejected_map.get(id(m))
            if rec is not None and thread.get("cutOff") == m.get("id") and m.get("answer") == store.CUT_OFF_ANSWER:
                wait(tid, thread, m, record=rec, allow_cut_off=True)
            if id(m) in retired_ids and m.get("remoteWait") and not store.message_finished(m):
                for field in ("remoteWait", "blockingTurn", "alerted"):
                    m.pop(field, None)
            key = (tid, m.get("text"), repr(m.get("attachments")))
            if m.get("state") == "answered":
                answered.add(key)
            elif (m.get("state") == "failed" and not m.get("cloudInput") and owner(m) and not m.get("dropped") and key not in answered
                  and re.search(r"active turn|thread/resume failed", m.get("answer") or "", re.I)):
                lost.setdefault(tid, []).append(str(m["id"]))
                excerpt[tid] = textrules.short(m.get("text") or "", 160)
        for tid, item in store.state["threads"].items():
            if tid not in lost:
                item.pop("undelivered", None)
        for tid, ids in lost.items():
            t = store.state["threads"].get(tid)
            if t and t.get("undelivered") != ids:
                t.update(undelivered=ids, complete=False, claimsDone=False,
                         needs="Undelivered instruction · " + ", ".join(reversed(ids)) + " · " + excerpt[tid])
                if t.get("status") == "done":
                    t["status"] = "need"


def rejected(tid, t, msg):
    record = cloudturns.get_guard(tid)
    if (isinstance(record, dict) and record.get("status") == "refused-active"
            and record.get("thread") == tid and record.get("run") == t.get("runId")
            and _matches_message(record, msg) and record.get("provider") == CODEX
            and record.get("session") and record["session"] == t.get("cloudSid")
            and not record.get("turn") and not record.get("client_message")):
        return record
    return None


def wait(tid, t, msg, *, record=None, allow_cut_off=False):
    if msg.get("state") == "stopped" and not (
        allow_cut_off and t.get("cutOff") == msg.get("id") and msg.get("answer") == store.CUT_OFF_ANSWER
    ):
        return False
    if record is None:
        record = rejected(tid, t, msg)
    if not record:
        return False
    delivery_id = msg.get("deliveryId") or msg["id"]
    if store.message_finished(msg) and (allow_cut_off or store.is_committed_finished(msg)):
        store.preserve_finished(msg, carry_authority=True)
    for field in ("answer", "answeredAt", "brokeOff", "limit", "live", "stalled", "incomplete"):
        msg.pop(field, None)
    msg.update(state="queued", remoteWait=time.time(), deliveryId=delivery_id)
    t.update(status="working", needs=WAIT, complete=False, claimsDone=False)
    for field in ("limit", "autoContinue", "cutOff"):
        t.pop(field, None)
    return True


def next_message(queued):
    # the user's answer to its cloud task's question (cloudAnswer: it ended the pause) goes before what waited earlier
    return (next((m for m in queued if m.get("cloudAnswer")), None)
            or next((m for m in queued if owner(m)), None)
            or next((m for m in queued if m.get("now")), queued[0] if queued else None))


def resolve(tid, info, record, data, ready):
    """Only retire the refused launch. No answer from a different turn belongs to this message."""
    from . import continuity
    t = store.state["threads"][tid]
    msg = next((m for m in reversed(store.state["messages"])
                if m["thread"] == tid and m.get("state") == "queued" and m.get("remoteWait")
                and _matches_message(record, m)), None)
    if (not msg or msg["state"] != "queued" or not msg.get("remoteWait") or rejected(tid, t, msg) != record
            or info.get("run") != record.get("run") or not t.get("cloud") or t.get("hold") or t.get("held")):
        return
    history = data.get("history") if isinstance(data, dict) and data.get("session") == record["session"] else None
    turns = [p["turn"] for p in history] if (isinstance(history, list) and all(
        isinstance(p, dict) and isinstance(p.get("turn"), dict) for p in history)) else []
    active = next((r.get("id") for r in turns if r.get("status") == "inProgress"), None)
    if active:
        if msg.get("blockingTurn") != active:
            msg["blockingTurn"] = active
            store.save_and_push()
        return
    terminal = bool(turns) and all(r.get("id") and r.get("status") in ("completed", "failed", "interrupted") for r in turns)
    if not terminal or (msg.get("blockingTurn") and not any(r["id"] == msg["blockingTurn"] for r in turns)):
        if ready is None or time.time() - msg["remoteWait"] < OBSERVE_SECONDS:
            return
        if not continuity.failover(tid, t, msg, {"engine": CODEX, "kind": "observation"}, available_cloud=ready):
            if not msg.get("alerted"):
                msg["alerted"] = True
                t["needs"] = WAIT + " · history unavailable and no eligible subscription cloud"
                store.log_decision({"thread": tid, "decision": "cloud-observation-unavailable", "reason": t["needs"]})
                store.save_and_push()
            return
    released = cloudturns.release_guard(
        tid, info["run"], state="released", reason="refused-active-resolved",
        expected_run=info["run"], expected_version=str(info.get("version") or "") or None,
    )
    if not released:
        return
    for field in ("remoteWait", "blockingTurn", "alerted"):
        msg.pop(field, None)
    t.update(needs="", status="working")
    store.save_and_push()
