"""Bounded native Cloud history collection. No resume, prompt, steering or cancellation."""
import json
import os
import pathlib
import subprocess
import threading
import time
from typing import Any

from . import cloud, cloudmerge, cloudturns, config, delivery, store, textrules
from .engines import codex_cloud

_busy = threading.Lock()
_next = 0.0
_cursor = 0


def read(exe, cwd, *args):
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
    result = subprocess.run([exe, "--board-observe", *args], cwd=cwd, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=30, encoding="utf-8", env=env)
    return result.stdout.strip() if result.returncode == 0 else ""


def match(record, data):
    if not record.get("session") or data.get("session") != record["session"]:
        return None
    for page in data["history"]:
        turn = page["turn"]
        turn_id = turn["id"]
        if not turn_id:
            continue
        items = [i["item"] for i in page["items"] if i.get("turnId") == turn_id]
        if record.get("turn"):
            if turn_id != record["turn"]:
                continue
        elif not record.get("client_message") or not any(
                i.get("type") == "userMessage" and i.get("clientId") == record["client_message"] for i in items):
            continue
        if turn["status"] != "completed" or turn.get("error"):
            return None
        answers = [i["text"] for i in items if i.get("type") == "agentMessage" and i.get("phase") == "final_answer"]
        if len(answers) == 1 and isinstance(answers[0], str) and answers[0].strip():
            return answers[0]
    return None


def pre_receipt_turn(record: dict[str, Any], data: Any) -> tuple[str, str | None] | None:
    """For pre-patch sessions lacking turn/client_message: only when --board-observe confirms every remote turn is
    completed (zero inProgress or other non-completed turns), return (newest_turn_id, final_answer_or_None)."""
    if record.get("turn") or record.get("client_message"):
        return None
    if not record.get("session") or not isinstance(data, dict) or data.get("session") != record["session"]:
        return None
    history = data.get("history")
    if not isinstance(history, list) or not history:
        return None
    for page in history:
        if not isinstance(page, dict):
            return None
        turn = page.get("turn")
        if (not isinstance(turn, dict) or not isinstance(page.get("items"), list)
                or not turn.get("id") or turn.get("status") != "completed"):
            return None
    newest = history[0]
    turn = newest["turn"]
    turn_id = str(turn["id"])
    items = [i["item"] for i in newest["items"]
             if isinstance(i, dict) and i.get("turnId") == turn_id and isinstance(i.get("item"), dict)]
    answer = None
    if not turn.get("error"):
        answers = [i["text"] for i in items if i.get("type") == "agentMessage" and i.get("phase") == "final_answer"]
        if len(answers) == 1 and isinstance(answers[0], str) and answers[0].strip():
            answer = answers[0]
    return turn_id, answer


def observe(tid, exe):
    with store.lock:
        info = cloudturns.request_info(tid)
        if not info.get("can_abandon") or info.get("damaged"):
            return
        t = store.state["threads"][tid]
        if t.get("hold") or t.get("runId") != info["run"]:
            return
        record = cloudturns.get_guard(tid) if cloudturns.has_guard(tid) else cloudturns.legacy_receipt(tid, t)
        if not record or not record.get("message"):
            return
        session = record.get("session") or t.get("cloudSid") or ""
        if not session:
            return
        if not record.get("session"):
            record = {**record, "session": session}
        cwd = t["cwd"]
        waiting_since = next((m.get("remoteWait") for m in reversed(store.state["messages"])
                              if m["thread"] == tid and m.get("state") == "queued" and m.get("remoteWait")
                              and not m.get("dropped")
                              and record["message"] in (m.get("id"), m.get("supersedes"), m.get("deliveryId"))), None)
    args = [record["session"]]
    if record.get("turn"):
        args.append(record["turn"])
    refused = record.get("status") == "refused-active"
    ready = None
    try:
        data = json.loads(read(exe, cwd, *args)) if exe else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        if not refused:
            raise
        data = {}
    if refused and waiting_since and time.time() - waiting_since >= delivery.OBSERVE_SECONDS:
        ready = cloud.available_providers()
    _apply_history(tid, info, record, data, ready)


def _apply_history(tid, info, record, data, ready=None):
    """Revalidate the local guard after reading remote history outside the lock."""
    path = cloudturns.guard(tid)
    refused = record.get("status") == "refused-active"
    answer = None if refused else match(record, data)
    pre_receipt = None if (refused or answer is not None) else pre_receipt_turn(record, data)
    reconcile_only = False
    pre_turn_id = ""
    with store.lock:
        current = cloudturns.request_info(tid)
        if not current.get("can_abandon") or current["version"] != info["version"] or current["run"] != info["run"]:
            return
        t = store.state["threads"][tid]
        if t.get("hold") or t.get("runId") != info["run"]:
            return
        if refused:
            delivery.resolve(tid, info, record, data, ready)
            return
        msg = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid
                    and (m["id"] == record["message"] or
                         (m.get("supersedes") == record["message"] and m.get("observedRun") == info["run"]))), None)
        if answer is None and pre_receipt is not None:
            pre_turn_id, pre_answer = pre_receipt
            if msg and msg.get("state") == "stopped" and (t.get("cutOff") != msg["id"] or msg.get("answer") != store.CUT_OFF_ANSWER):
                return
            if not msg or msg.get("state") == "deleted" or (msg.get("state") == "answered" and msg.get("observedRun") != info["run"]):
                reconcile_only = True
            else:
                prev_answers: set[str] = set()
                for m in store.state["messages"]:
                    if (m.get("thread") == tid and m.get("state") == "answered"
                            and m is not msg and m.get("id") != record["message"]
                            and m.get("supersedes") != record["message"]):
                        raw = str(m.get("answer") or "")
                        if raw.strip():
                            prev_answers.add(raw.strip())
                            prev_answers.add(textrules.split_closing(raw).strip())
                if (pre_answer and pre_answer.strip() not in prev_answers
                        and textrules.split_closing(pre_answer).strip() not in prev_answers):
                    answer = pre_answer
                else:
                    reconcile_only = True
        if reconcile_only:
            t.pop("observingCloud", None)
            if str(t.get("needs") or "").startswith((cloudturns.WAIT, "Observing active Codex Cloud turn")):
                t["needs"] = ""
            if not cloudturns.has_guard(path):
                t["observedRun"] = info["run"]
            t["updated"] = store.now()
            store.save_and_push()
        elif not answer:
            if not isinstance(data, dict) or data.get("session") != record["session"]:
                return
            raw_history = data.get("history")
            history = raw_history if isinstance(raw_history, list) else []
            if any(isinstance(p, dict) and isinstance(p.get("turn"), dict) and p["turn"].get("status") == "inProgress" for p in history):
                if not t.get("observingCloud"):
                    t["observingCloud"] = True
                    t["needs"] = "Observing active Codex Cloud turn. New submissions are blocked."
                    store.save_and_push()
            elif t.pop("observingCloud", None):
                t["needs"] = cloudturns.WAIT
                store.save_and_push()
            return
        else:
            if not msg or msg.get("state") == "deleted" or msg.get("review"):
                return
            if msg.get("state") == "stopped":
                # The watcher was interrupted. Only its exact verified remote
                # result may supersede this record. A user stop stays terminal.
                if t.get("cutOff") != msg["id"] or msg.get("answer") != store.CUT_OFF_ANSWER:
                    return
                t.pop("cutOff")
            if msg.get("state") == "answered" and msg.get("observedRun") != info["run"]:
                return
            if msg.get("state") == "answered" and msg.get("observedRun") == info["run"]:
                if msg.get("answer") != answer:
                    raise ValueError("Collected native result changed; request remains guarded")
            else:
                store.preserve_finished(msg)
                msg.update(state="answered", answer=answer, answeredAt=store.now(), observedRun=info["run"])
            t.pop("observingCloud", None)
            summary = textrules.parse_summary(answer)
            t.update(needs=summary.get("needs") or "", updated=store.now(), status="need", observedRun=info["run"],
                     done=summary.get("done") or "", left=summary.get("left") or "")
            if not t.get("cloudSid"):
                t.update(cloudSid=record["session"], cloudModel=record.get("model"), cloudSessionEnv=record.get("environment"))
            store.save_and_push()
    store.flush(isolate_conflicts=True)
    with store.lock:
        if cloudturns.guard_version(path) != info["version"] or t.get("hold") or t.get("runId") != info["run"]:
            return
        if reconcile_only:
            if cloudturns.has_guard(path) and not cloudturns.reconcile_pre_receipt(tid, info["run"], turn_id=pre_turn_id):
                return
            store.log_decision({"thread": tid, "decision": "cloud-pre-receipt-reconciled", "run": info["run"], "turn": pre_turn_id})
            store.save_and_push()
            return
        if cloudturns.has_guard(path):
            cloudturns.completed(path)
        if msg is not None:
            cloudmerge.handle(tid, msg)
        extra = {"pre_receipt": True, "turn": pre_turn_id} if pre_turn_id else {}
        store.log_decision({"thread": tid, "decision": "cloud-turn-collected", "run": info["run"], **extra})
        store.save_and_push()


def worker():
    global _cursor
    try:
        with store.lock:
            waiting = {m["thread"] for m in store.state["messages"]
                       if m.get("remoteWait") and not m.get("dropped") and not store.message_finished(m)}
            ids = [tid for tid, t in store.state["threads"].items() if t.get("cloud") and cloud.provider(t) == "codex"
                   and t.get("run") != "running" and t.get("status") != "done" and not t.get("hold") and t.get("runId")]
        if not ids:
            return
        exe = codex_cloud.executable()
        try:
            if (not codex_cloud.standalone(exe) or config.refused_exe(exe) or not pathlib.Path(exe).is_file()
                    or read(exe, config.HERE) != "board-history-v1"):
                exe = ""
        except (OSError, subprocess.SubprocessError):
            exe = ""
        probes = 0
        for _ in range(min(256, len(ids))):
            tid = ids[_cursor % len(ids)]
            _cursor += 1
            if not exe and tid not in waiting:
                continue
            if not cloudturns.has_guard(tid):
                with store.lock:
                    t = store.state["threads"].get(tid) or {}
                    if not (t.get("needs") or t.get("cutOff")) or not cloudturns.legacy_receipt(tid, t):
                        continue
            probes += 1
            try:
                observe(tid, exe)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
                store.log_decision({"thread": tid, "decision": "cloud-observation-error", "reason": type(exc).__name__})
            if probes >= 8:
                break
    except (OSError, subprocess.SubprocessError):
        return
    finally:
        _busy.release()


def tick():
    global _next
    if time.monotonic() >= _next and _busy.acquire(False):
        _next = time.monotonic() + 30
        threading.Thread(target=worker, daemon=True).start()
