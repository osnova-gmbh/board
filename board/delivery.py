"""Owner instructions and native Codex pre-submission refusals. Called under store.lock."""
import json
import re
import time

from . import cloudturns, holds, store, textrules

WAIT = "Queued · waiting for remote turn"
REFUSAL = "Error: remote thread already has an active turn"
OBSERVE_SECONDS = 120


def owner(m):
    return holds.user_message(m) and not (m.get("compact") or m.get("from_thread") or m.get("from_orch"))


def pending(tid):
    answered = set()
    for m in reversed(store.state["messages"]):
        if m.get("thread") != tid or m.get("dropped"):
            continue
        key = (m.get("text"), repr(m.get("attachments")))
        if m.get("state") == "answered":
            answered.add(key)
        elif owner(m) and (m.get("state") in ("queued", "running", "steering", "steered", "pending", "intake")
                           or (m.get("state") == "failed" and key not in answered)):
            return True
    return False


def dismiss(tid):
    """User moved tid to done: dismiss pending/undelivered owner instructions and clear any non-running guard."""
    for m in store.state["messages"]:
        if m.get("thread") != tid or m.get("dropped") or not owner(m):
            continue
        if m.get("state") in ("queued", "running", "steering", "steered", "pending", "intake", "failed"):
            m["dropped"] = True
            for field in ("remoteWait", "blockingTurn", "alerted"):
                m.pop(field, None)
            if m.get("state") in ("queued", "pending", "intake"):
                m["state"] = "stopped"
    t = store.state["threads"].get(tid) or {}
    t.pop("undelivered", None)
    if str(t.get("needs") or "").startswith(("Undelivered instruction", WAIT, cloudturns.WAIT)):
        t["needs"] = ""
    path = cloudturns.guard(tid)
    if path.exists() and tid not in store.procs:
        archive = cloudturns.abandoned_run(path, str(t.get("runId") or "done"))
        archive.parent.mkdir(parents=True, exist_ok=True)
        dest = archive if not archive.exists() else archive.with_name(f"{archive.name}-{time.time_ns()}")
        cloudturns._write_json(path / "released.json", {"reason": "user-done", "at": store.now()})
        path.rename(dest)


def backfill():
    answered = set()
    lost: dict[str, list[str]] = {}
    excerpt = {}
    for m in reversed(store.state["messages"]):
        tid = m["thread"]
        thread = store.state["threads"].get(tid) or {}
        if thread.get("cutOff") == m.get("id") and m.get("answer") == store.CUT_OFF_ANSWER and rejected(tid, thread, m):
            m["state"] = "queued"
            wait(tid, thread, m)
        if m.get("remoteWait") and not cloudturns.guard(tid).exists() and cloudturns.retired(cloudturns.guard(tid), thread.get("runId", "")):
            m.pop("remoteWait")
        key = (tid, m.get("text"), repr(m.get("attachments")))
        if m.get("state") == "answered":
            answered.add(key)
        elif (m.get("state") == "failed" and owner(m) and not m.get("dropped") and key not in answered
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
    try:
        record = json.loads((cloudturns.guard(tid) / "request.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (isinstance(record, dict) and record.get("status") == "refused-active"
            and record.get("thread") == tid and record.get("run") == t.get("runId")
            and record.get("message") == msg.get("id") and record.get("provider") == "codex"
            and record.get("session") and record["session"] == t.get("cloudSid")
            and not record.get("turn") and not record.get("client_message")):
        return record
    return None


def wait(tid, t, msg):
    if msg.get("state") == "stopped" or not rejected(tid, t, msg):
        return False
    for field in ("answer", "answeredAt", "brokeOff", "limit", "live", "stalled"):
        msg.pop(field, None)
    msg.update(state="queued", remoteWait=time.time(), deliveryId=msg.get("deliveryId") or msg["id"])
    t.update(status="working", needs=WAIT, complete=False, claimsDone=False)
    for field in ("limit", "autoContinue", "cutOff"):
        t.pop(field, None)
    return True


def next_message(queued):
    return (next((m for m in queued if owner(m)), None)
            or next((m for m in queued if m.get("now")), queued[0] if queued else None))


def resolve(tid, info, record, data, ready):
    """Only retire the refused launch. No answer from a different turn belongs to this message."""
    from . import continuity
    t = store.state["threads"][tid]
    msg = next((m for m in store.state["messages"] if m["thread"] == tid and m["id"] == record["message"]), None)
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
        if not continuity.failover(tid, t, msg, {"engine": "codex", "kind": "observation"}, available_cloud=ready):
            if not msg.get("alerted"):
                msg["alerted"] = True
                t["needs"] = WAIT + " · history unavailable and no eligible subscription cloud"
                store.log_decision({"thread": tid, "decision": "cloud-observation-unavailable", "reason": t["needs"]})
                store.save_and_push()
            return
    path = cloudturns.guard(tid)
    archive = cloudturns.abandoned_run(path, info["run"])
    archive.parent.mkdir(parents=True, exist_ok=True)
    cloudturns._write_json(path / "released.json", {"run": info["run"], "at": store.now()})
    path.rename(archive)
    for field in ("remoteWait", "blockingTurn", "alerted"):
        msg.pop(field, None)
    t.update(needs="", status="working")
    store.save_and_push()
