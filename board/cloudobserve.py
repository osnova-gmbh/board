"""Bounded native Cloud history collection. No resume, prompt, steering or cancellation."""
import json
import os
import pathlib
import re
import subprocess
import threading
import time
from typing import Any

from . import cloud, cloudmerge, cloudturns, config, delivery, engines, store, summaries, textrules, winverify
from .engines import codex_cloud

_busy = threading.Lock()
_next = 0.0
_cursor = 0
_REF_LINE_RE = re.compile(r"\((?:order|decision|message)\s+([a-z2-7]{8})\b[^)]*\)", re.I)
_WAIT_PREFIXES = ("Cloud request already collected/retired", cloudturns.WAIT, cloudturns.NO_SESSION)


def _user_text(items):
    parts = []
    for item in items:
        if item.get("type") != "userMessage":
            continue
        if isinstance(item.get("text"), str) and item["text"].strip():
            parts.append(item["text"])
        content = item.get("content")
        if isinstance(content, list):
            for chunk in content:
                if isinstance(chunk, dict) and isinstance(chunk.get("text"), str) and chunk["text"].strip():
                    parts.append(chunk["text"])
    return "\n".join(parts)


def _norm_prompt(text):
    clean = _REF_LINE_RE.sub(" ", str(text or ""))
    clean = re.sub(r"(?i)^(?:orchestrator(?: \([^)]*\))?|decision):\s*", "", clean.strip())
    return " ".join(clean.lower().split())


def _fuzzy_prompt_match(record, items):
    body = _user_text(items)
    if not body:
        return False
    msg_ref = str(record.get("msg_ref") or "").strip().lower()
    if msg_ref and re.search(rf"\b(?:order|decision|message)\s+{re.escape(msg_ref)}\b", body, re.I):
        return True
    want = _norm_prompt(record.get("prompt_text") or "")
    if not want:
        return False
    have = _norm_prompt(body)
    if want == have or (len(want) >= 24 and want in have):
        return True
    want_tokens = {w for w in re.findall(r"[a-z0-9_./:-]{3,}", want)}
    have_tokens = {w for w in re.findall(r"[a-z0-9_./:-]{3,}", have)}
    if len(want_tokens) >= 4 and have_tokens:
        overlap = len(want_tokens & have_tokens) / len(want_tokens)
        return overlap >= 0.85
    return False


def read(exe, cwd, *args):
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
    # History belongs to the remote session, even when its local worktree is gone.
    observe_cwd = cwd if cwd and os.path.isdir(cwd) else config.HERE
    result = subprocess.run([exe, "--board-observe", *args], cwd=observe_cwd, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=30, encoding="utf-8", env=env)
    return result.stdout.strip() if result.returncode == 0 else ""


def match(record, data, *, exact_only=False, distinguish_empty=False):
    if not isinstance(data, dict) or not record.get("session") or data.get("session") != record["session"]:
        return None
    fuzzy_matches = []
    prev_answers = {str(x).strip() for x in (record.get("prev_answers") or ()) if str(x).strip()}
    for page in data["history"]:
        turn = page["turn"]
        turn_id = turn["id"]
        if not turn_id:
            continue
        items = [i["item"] for i in page["items"] if i.get("turnId") == turn_id]
        exact = False
        if record.get("turn"):
            if turn_id == record["turn"]:
                exact = True
        elif record.get("client_message") and any(
                i.get("type") == "userMessage" and i.get("clientId") == record["client_message"] for i in items):
            exact = True
        if exact:
            if turn["status"] != "completed" or turn.get("error"):
                return None
            answers = [i["text"] for i in items if i.get("type") == "agentMessage" and i.get("phase") == "final_answer"]
            if len(answers) == 1 and isinstance(answers[0], str) and answers[0].strip():
                return answers[0]
            if distinguish_empty and all(isinstance(a, str) and not a.strip() for a in answers):
                return ""
            return None
        if record.get("client_message") and any(i.get("type") == "userMessage" and i.get("clientId") for i in items):
            continue
        if not exact_only and not record.get("turn") and _fuzzy_prompt_match(record, items):
            if turn["status"] != "completed" or turn.get("error"):
                continue
            answers = [i["text"] for i in items if i.get("type") == "agentMessage" and i.get("phase") == "final_answer"]
            if len(answers) == 1 and isinstance(answers[0], str) and answers[0].strip():
                ans = answers[0]
                if ans.strip() not in prev_answers:
                    fuzzy_matches.append(ans)
    if len(fuzzy_matches) == 1:
        return fuzzy_matches[0]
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
        has_guard = cloudturns.has_guard(tid)
        held = bool(t.get("hold"))
        if tid in store.procs or t.get("run") == "running":
            return
        if (held or not has_guard) and t.get("runId") != info["run"]:
            return
        record = cloudturns.get_guard(tid) if has_guard else cloudturns.legacy_receipt(tid, t)
        if not record or not record.get("message"):
            return
        if held and (record.get("status") == "refused-active" or not record.get("session")
                     or not (record.get("turn") or record.get("client_message"))):
            return
        session = record.get("session") or t.get("cloudSid") or ""
        if not session:
            if held:
                return
            created = store.ts(info.get("created_at"))
            if not has_guard or not created or time.time() - created < delivery.OBSERVE_SECONDS:
                return
            why = "launch process gone and no session ID after the observation window"
            if not cloudturns.release_guard(
                    tid, info["run"], state="abandoned", reason=why, expected_run=info["run"],
                    expected_version=info["version"], audit_extra={"by": "observer", "remote_status": "unknown"}):
                return
            if t.get("runId") == info["run"] and t.get("cutOff") == record["message"]:
                t.pop("cutOff")
            if str(t.get("needs") or "").startswith((cloudturns.NO_SESSION, cloudturns.WAIT, "Observing active Codex Cloud turn")):
                t["needs"] = ""
            t.pop("observingCloud", None)
            store.log_decision({"thread": tid, "decision": "cloud-request-abandoned", "source": "observer",
                                "run": info["run"], "message": record["message"], "remote_status": "unknown", "reason": why})
            store.save_and_push()
            return
        if not exe and record.get("status") != "refused-active":
            return
        if not record.get("session"):
            record = {**record, "session": session}
        cwd = t.get("cwd")
        waiting_since = next((m.get("remoteWait") for m in reversed(store.state["messages"])
                              if m["thread"] == tid and m.get("state") == "queued" and m.get("remoteWait")
                              and not m.get("dropped")
                              and record["message"] in (m.get("id"), m.get("supersedes"), m.get("deliveryId"))), None)
        target_msg = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid
                           and (m.get("id") == record["message"] or m.get("supersedes") == record["message"])), None)
        if target_msg and record.get("status") != "refused-active":
            prev_answers = [
                str(m.get("answer") or "").strip() for m in store.state["messages"]
                if m.get("thread") == tid and m.get("state") == "answered" and m is not target_msg
                and m.get("id") != record["message"] and m.get("supersedes") != record["message"]
            ]
            record = {**record, "prompt_text": target_msg.get("text") or "",
                      "msg_ref": target_msg.get("ref") or "", "prev_answers": prev_answers}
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
    _apply_history(tid, info, record, data, ready, exact_only=held)


def _apply_history(tid, info, record, data, ready=None, *, exact_only=False):
    """Revalidate the local guard after reading remote history outside the lock."""
    path = cloudturns.guard(tid)
    refused = record.get("status") == "refused-active"
    reconcile_only = False
    pre_turn_id = ""
    with store.lock:
        current = cloudturns.request_info(tid)
        if not current.get("can_abandon") or current["version"] != info["version"] or current["run"] != info["run"]:
            return
        t = store.state["threads"][tid]
        has_guard = cloudturns.has_guard(path)
        held = bool(t.get("hold"))
        exact_only = exact_only or held
        if tid in store.procs or t.get("run") == "running":
            return
        if (exact_only or not has_guard) and t.get("runId") != info["run"]:
            return
        if refused:
            if not exact_only:
                delivery.resolve(tid, info, record, data, ready)
            return
        answer = match(record, data, exact_only=exact_only)
        if exact_only and (answer is None or t.get("cloudSid") not in (None, "", record["session"])):
            return
        pre_receipt = pre_receipt_turn(record, data) if answer is None else None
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
            if not msg or msg.get("state") == "deleted" or msg.get("review") or (exact_only and msg.get("dropped")):
                return
            if msg.get("state") == "stopped":
                # The watcher was interrupted. Only its exact verified remote
                # result may supersede this record. A user stop stays terminal.
                if t.get("cutOff") != msg["id"] or msg.get("answer") != store.CUT_OFF_ANSWER:
                    return
                t.pop("cutOff")
            if msg.get("state") == "answered" and msg.get("observedRun") != info["run"]:
                if msg.get("answer") != answer:
                    return
                _clear_wait_banner(t)
                if not held:
                    t["updated"] = store.now()
                store.save_and_push()
                msg = None
            elif msg.get("state") == "answered" and msg.get("observedRun") == info["run"]:
                if msg.get("answer") != answer:
                    raise ValueError("Collected native result changed; request remains guarded")
            else:
                store.preserve_finished(msg)
                msg.update(state="answered", answer=answer, answeredAt=store.now(), observedRun=info["run"])
            if msg is not None:
                _record_answer(t, msg, record, answer)
                store.save_and_push()
    store.flush(isolate_conflicts=True)
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        if (cloudturns.guard_version(path) != info["version"] or tid in store.procs or t.get("run") == "running"
                or not t or t.get("held") or t.get("status") == "done"):
            return
        if reconcile_only:
            if t.get("hold"):
                return
            if cloudturns.has_guard(path) and not cloudturns.reconcile_pre_receipt(
                tid, info["run"], turn_id=pre_turn_id, expected_version=str(info.get("version") or "")
            ):
                return
            store.log_decision({"thread": tid, "decision": "cloud-pre-receipt-reconciled", "run": info["run"], "turn": pre_turn_id})
            store.save_and_push()
            return
        if cloudturns.has_guard(path):
            cloudturns.completed(
                path, expected_run=info["run"], expected_version=str(info.get("version") or "") or None)
        extra = {"pre_receipt": True, "turn": pre_turn_id} if pre_turn_id else {}
        store.log_decision({"thread": tid, "decision": "cloud-turn-collected", "run": info["run"], **extra})
        store.save_and_push()
    _finish_observed(tid)


def _clear_wait_banner(t):
    t.pop("observingCloud", None)
    if str(t.get("needs") or "").startswith((*_WAIT_PREFIXES, "Observing active Codex Cloud turn")):
        t["needs"] = ""


def _record_answer(t, msg, record, answer):
    _clear_wait_banner(t)
    t.update(observedRun=msg["observedRun"], cloudObservedPending=msg["id"])
    if not t.get("hold"):
        summary = textrules.parse_summary(answer)
        t.update(needs=summary.get("needs") or "", updated=store.now(), status="need",
                 done=summary.get("done") or "", left=summary.get("left") or "")
    if record.get("session") and not t.get("cloudSid"):
        t.update(cloudSid=record["session"], cloudModel=record.get("model"), cloudSessionEnv=record.get("environment"))


def _finish_observed(tid: str) -> bool:
    """Dispatch a persisted answer's follow-up work after collection and release of any hold."""
    with store.lock:
        t = store.state["threads"].get(tid)
        if (not t or not t.get("cloud") or cloud.provider(t) != engines.CODEX or not t.get("cloudObservedPending")
                or t.get("hold") or t.get("held")
                or tid in store.procs or t.get("run") == "running" or t.get("status") == "done" or cloudturns.has_guard(tid)):
            return False
        mid = t.pop("cloudObservedPending")
        msg = next((m for m in store.state["messages"] if m.get("thread") == tid and m.get("id") == mid), None)
        if (msg and msg.get("state") == "answered" and msg.get("answer") and not msg.get("review")
                and msg.get("observedRun") == t.get("observedRun")):
            _clear_wait_banner(t)
            if not winverify.handle(tid, msg):
                cloudmerge.handle(tid, msg)
            if not msg.get("summary") and not msg.get("summarizing"):
                msg["summarizing"] = True
                threading.Thread(target=summaries.summarize_then_settle, args=(msg,), daemon=True).start()
        store.save_and_push()
    return True


def _interrupted(t, msg):
    return (msg.get("state") == "stopped" and msg.get("answer") == store.CUT_OFF_ANSWER
            and t.get("cutOff") == msg.get("id"))


def _reconcile_collected(tid: str, exe: str) -> bool:
    """Recover queued or interrupted turns whose relay retired the request before the answer was saved."""
    path = cloudturns.guard(tid)
    blocked_prefixes = _WAIT_PREFIXES
    with store.lock:
        t = store.state["threads"].get(tid)
        if (not t or t.get("held") or t.get("status") == "done" or t.get("cloudObservedPending")
                or tid in store.procs or t.get("run") == "running" or cloudturns.has_guard(path)):
            return False
        held = bool(t.get("hold"))
        blocked_msg = next(
            (m for m in store.state["messages"]
             if m.get("thread") == tid and not m.get("review") and not m.get("dropped")
             and (m.get("state") == "queued" or _interrupted(t, m))
             and cloudturns.seen(path, str(m.get("id") or ""))),
            None,
        )
        if blocked_msg is None:
            if not held and str(t.get("needs") or "").startswith(blocked_prefixes) and not cloudturns.legacy_receipt(tid, t):
                t.pop("observingCloud", None)
                t["needs"] = ""
                t["updated"] = store.now()
                store.log_decision({"thread": tid, "decision": "cloud-stale-wait-cleared", "source": "rule"})
                store.save_and_push()
                return True
            return False
        interrupted = _interrupted(t, blocked_msg)
        mid = str(blocked_msg.get("id") or "")
        cwd = str(t.get("cwd") or "")
        prompt_text = str(blocked_msg.get("text") or "")
        msg_ref = str(blocked_msg.get("ref") or "")
        prev_answers = [
            str(m.get("answer") or "").strip() for m in store.state["messages"]
            if m.get("thread") == tid and m.get("state") == "answered" and m is not blocked_msg
        ]
    record = cloudturns.collected_receipt(tid, mid)
    if record:
        record = {**record, "prompt_text": prompt_text, "msg_ref": msg_ref, "prev_answers": prev_answers}
    if held and (not record or record.get("status") != "completed"
                                  or not (record.get("turn") or record.get("client_message"))):
        return False
    answer = None
    exact_answer = None
    turn_failed = False
    empty_turn = False
    if record and record.get("status") == "completed" and record.get("session") and exe:
        args = [str(record["session"])]
        if record.get("turn"):
            args.append(str(record["turn"]))
        try:
            data = json.loads(read(exe, cwd, *args))
        except (OSError, ValueError, subprocess.SubprocessError):
            data = {}
        if isinstance(data, dict) and data.get("session") == record.get("session"):
            exact_answer = match(record, data, exact_only=True, distinguish_empty=interrupted)
            empty_turn = exact_answer == ""
            answer = exact_answer if held or interrupted else match(record, data)
            if answer is None and not interrupted:
                pre = pre_receipt_turn(record, data)
                if pre is not None:
                    answer = pre[1]
            for page in data.get("history") or []:
                turn = page.get("turn") if isinstance(page, dict) else None
                if not isinstance(turn, dict):
                    continue
                if record.get("turn") and turn.get("id") != record.get("turn"):
                    continue
                if (turn.get("status") == "completed" and answer is None) or turn.get("status") in ("failed", "interrupted", "cancelled"):
                    turn_failed = True
                elif turn.get("status") == "inProgress":
                    return False
    elif record is None or record.get("status") in ("completed", "abandoned"):
        turn_failed = True
    with store.lock:
        t = store.state["threads"].get(tid)
        if (not t or t.get("held") or t.get("status") == "done" or t.get("cloudObservedPending")
                or tid in store.procs or t.get("run") == "running" or cloudturns.has_guard(path)):
            return False
        msg = next((m for m in store.state["messages"] if m.get("id") == mid and m.get("thread") == tid
                    and not m.get("dropped") and not m.get("review")), None)
        if msg is not blocked_msg:
            return False
        if held or t.get("hold") or interrupted:
            if (not record or record.get("run") != t.get("runId")
                    or t.get("cloudSid") not in (None, "", record.get("session"))):
                return False
            answer = exact_answer
            if (held or t.get("hold")) and not answer:
                return False
        if interrupted:
            if not _interrupted(t, msg) or not record:
                return False
            if not answer:
                if record.get("status") == "abandoned":
                    t.pop("cutOff")
                elif record.get("status") != "completed" or t.get("observedRun") == record["run"]:
                    return False
                elif empty_turn:
                    # Only a fresh continuation can use this session. Keep the original receipt fenced.
                    t.update(observedRun=record["run"], cloudSid=record["session"])
                else:
                    stopped = store.ts(msg.get("answeredAt"))
                    if not stopped or time.time() - stopped < delivery.OBSERVE_SECONDS:
                        return False
                    from . import limits
                    t.pop("cutOff")
                    limits.handoff(tid, t, msg, "Check the interrupted cloud turn before continuing",
                                   "The relay finished but its answer could not be verified", from_agent=False)
                _clear_wait_banner(t)
                store.save_and_push()
                return True
            t.pop("cutOff")
            store.preserve_finished(msg)
        elif msg.get("state") != "queued" or (answer is None and not turn_failed):
            return False
        if answer:
            msg.update(state="answered", answer=answer, answeredAt=store.now(),
                       observedRun=(record or {}).get("run") or t.get("runId") or "")
            _record_answer(t, msg, record, answer)
        elif record and record.get("status") == "abandoned":
            msg.update(state="stopped", remoteAbandoned=True)
            if str(t.get("needs") or "").startswith(blocked_prefixes):
                t["needs"] = ""
            t["updated"] = store.now()
        else:
            msg.update(state="stopped", answer="Cloud turn already collected or retired before persistence; inspect history.")
            if str(t.get("needs") or "").startswith(blocked_prefixes):
                t["needs"] = ""
            t["updated"] = store.now()
        t.pop("observingCloud", None)
        store.log_decision({"thread": tid, "decision": "cloud-collected-reconciled", "message": mid, "recovered": bool(answer)})
        store.save_and_push()
    if answer:
        # Persist the recovered answer before allowing any merge side effects.
        store.flush(isolate_conflicts=True)
        _finish_observed(tid)
    return True


def worker():
    global _cursor
    try:
        with store.lock:
            waiting = {m["thread"] for m in store.state["messages"]
                       if m.get("remoteWait") and not m.get("dropped") and not store.message_finished(m)}
            interrupted = {tid for tid, t in store.state["threads"].items() if t.get("cutOff")}
            blocked_queued = {
                m["thread"] for m in store.state["messages"]
                if m.get("state") == "queued" and not m.get("review")
                and str((store.state["threads"].get(m["thread"]) or {}).get("needs") or "").startswith(
                    ("Cloud request already collected/retired", cloudturns.WAIT, cloudturns.NO_SESSION))
            }
            ids = [tid for tid, t in store.state["threads"].items() if t.get("cloud") and cloud.provider(t) == "codex"
                   and t.get("run") != "running" and t.get("status") != "done" and not t.get("held") and t.get("runId")]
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
            if _finish_observed(tid):
                probes += 1
                if probes >= 8:
                    break
                continue
            if not exe and tid not in interrupted and tid not in waiting and tid not in blocked_queued and not cloudturns.has_guard(tid):
                continue
            if not cloudturns.has_guard(tid):
                if _reconcile_collected(tid, exe):
                    probes += 1
                    if probes >= 8:
                        break
                    continue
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
