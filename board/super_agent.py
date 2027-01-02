"""Super: the owner's chat, run exactly like ORCH, with a different task (prompts/super-prompt.md).

Super is the board thread `SUPER` (config.SUPER_ID). threads.ensure_chat_row makes it the way it makes ORCH's row: the
same engine, folder, driver and cloud placement, so every run goes through runs.start_run with ORCH's tools and
authority (prompts.prompt_for). Only two things set it apart:

- it never gets ORCH's per-thread events (events.record_event skips config.ORCH_LIKE, orch.flush_events feeds only
  ORCH). It hears the owner, high-level escalations (record_escalation, ingest_orchestrator_message,
  record_metrics_feedback) and
- its daemon check-in (periodic_tick, one of orch.WATCHES): while Super is idle, at most every `super_heartbeat_s`
  seconds, one short fleet snapshot plus the escalations waiting since the last one. A busy Super is never
  interrupted; an unchanged snapshot sends nothing.

The /api/super/* routes are thin shims over this module: the chat reads and writes the SUPER thread's own messages.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
import uuid
from typing import Any

from . import config, multi_orch, quota, result_cards, store, textrules

SUPER_ID = config.SUPER_ID
HEARTBEAT_S = 900.0                 # the default check-in cadence (board-settings.json "super_heartbeat_s")
MIN_HEARTBEAT_S = 60.0
MAX_FEED_ITEMS = 100
MAX_FINGERPRINTS = 1000
MAX_CHAT_TURNS = 200
SEVERITIES = ("info", "warning", "critical")
INBOX_REFUSAL = "Super accepts messages only from orchestrators, never directly from worker threads"
_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
CHECKIN_KIND = "super-checkin"      # orch_kind of the daemon's message to Super


def ensure_super() -> bool:
    """Super's row, made like ORCH's (threads.ensure_chat_row). True when it was made."""
    from . import threads
    return threads.ensure_chat_row(SUPER_ID, "Super", "supervise the board for the owner")


def _box_locked() -> dict[str, Any]:
    box = store.state.setdefault("superAgent", {})
    if not isinstance(box, dict):
        box = store.state["superAgent"] = {}
    for key in ("feed", "fingerprints", "pending"):
        if not isinstance(box.get(key), list):
            box[key] = []
    return box


def heartbeat_s() -> float:
    try:
        return max(MIN_HEARTBEAT_S, float(config.setting("super_heartbeat_s", HEARTBEAT_S)))
    except (TypeError, ValueError):
        return HEARTBEAT_S


# ---- escalations: the only board news that reaches Super, batched into its next check-in

def _escalate(kind: str, title: str, message: str, refs: dict[str, Any], fingerprint: str, *,
              severity: str = "critical") -> bool:
    """One feed item, deduplicated for good by fingerprint, waiting for Super's next check-in. True when new."""
    fp = hashlib.sha256(fingerprint.encode()).hexdigest()[:16]
    with store.lock:
        box = _box_locked()
        if fp in box["fingerprints"]:
            return False
        item = {"id": f"sf_{uuid.uuid4().hex[:10]}", "at": store.now(), "kind": kind, "severity": severity,
                "title": textrules.short(title, 80), "message": textrules.short(message, 240), "refs": refs,
                "fingerprint": fp}
        box["feed"] = [*box["feed"], item][-MAX_FEED_ITEMS:]
        box["fingerprints"] = [*box["fingerprints"], fp][-MAX_FINGERPRINTS:]
        box["pending"] = [*box["pending"], item["id"]][-MAX_FEED_ITEMS:]
    return True


def record_escalation(thread_id: str, title: str, summary: str, reason: str, fingerprint: str) -> bool:
    """A genuine blocker the board found (rounds, the zombie reconciler): reported to Super once."""
    new = _escalate("escalation", str(title or thread_id), str(summary or ""),
                    {"thread_id": str(thread_id), "reason": str(reason or "")}, f"ext:{fingerprint}")
    if new:
        store.log_decision({"thread": str(thread_id), "decision": "super-escalation", "source": "super",
                            "reason": textrules.short(str(summary or ""), 240), "kind": str(reason or "")})
    return new


def record_metrics_feedback(report_id: str, title: str, summary: str, recommendations: list[dict[str, Any]],
                            fingerprint: str) -> bool:
    """A post-release metrics evaluation (board/metrics_feedback.py): reported to Super once."""
    recs = [{"priority": str(r.get("priority") or ""), "kpi": str(r.get("kpi") or ""),
             "action": textrules.short(str(r.get("action") or ""), 240),
             "threads": [str(t) for t in (r.get("threads") or [])][:5]}
            for r in (recommendations or [])[:5] if isinstance(r, dict)]
    new = _escalate("metrics_feedback", str(title or report_id), str(summary or ""),
                    {"report_id": str(report_id), "recommendations": recs}, f"metrics:{fingerprint}", severity="info")
    if new:
        store.log_decision({"thread": "ORCH", "decision": "super-metrics-feedback", "source": "super",
                            "reason": textrules.short(str(summary or ""), 240), "report": str(report_id)})
    return new


def orchestrator_sender(sender_id: str) -> str:
    """The canonical sender when sender_id names an orchestrator ("ORCH", a live scoped orchestrator, or "BOARD");
    "" for anyone else (a worker thread, an unknown or retired id)."""
    sid = str(sender_id or "").strip()
    if sid in (multi_orch.BASE_THREAD, multi_orch.BASE_ID):
        return multi_orch.BASE_THREAD
    if sid == "BOARD":
        return "BOARD"
    with store.lock:
        is_thread = sid in (store.state.get("threads") or {})
    if not sid or is_thread:
        return ""
    rec = multi_orch.get_orchestrator(sid)
    if rec and rec.get("role") == "batch" and rec.get("status") in ("active", "draining"):
        return sid
    return ""


def ingest_orchestrator_message(sender_id: str, message: str, *, kind: str = "report", severity: str = "info",
                                refs: dict[str, Any] | None = None, now: str | None = None) -> dict[str, Any]:
    """An orchestrator's report to Super. PermissionError for a sender that is no orchestrator, ValueError for a
    malformed report. Only a critical report escalates; the rest is logged and never reaches Super."""
    sender = orchestrator_sender(sender_id)
    if not sender:
        store.log_decision_once({"thread": "BOARD", "decision": "super-inbox-refused", "source": "board",
                                 "message": textrules.short(f"refused sender {str(sender_id or '')[:48]!r}", 160)},
                                f"super-inbox-refused:{str(sender_id or '')[:48]}", quiet_s=3600.0)
        raise PermissionError(INBOX_REFUSAL)
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message must be a non-empty string")
    clean_kind = str(kind or "report").strip().lower()
    if not _KIND_RE.match(clean_kind):
        raise ValueError("kind must be a short lowercase slug")
    clean_sev = str(severity or "info").strip().lower()
    if clean_sev not in SEVERITIES:
        raise ValueError("severity must be info, warning or critical")
    if refs is not None and not isinstance(refs, dict):
        raise ValueError("refs must be an object")
    clean_refs = {textrules.short(k, 40): textrules.short(str(v), 120) for k, v in list((refs or {}).items())[:12]
                  if isinstance(k, str) and isinstance(v, (str, int, float, bool))}
    text = textrules.short(" ".join(message.split()), 500)
    entry_id = f"oi_{uuid.uuid4().hex[:10]}"
    escalated = clean_sev == "critical" and _escalate(
        "escalation", f"{sender}: {clean_kind.replace('_', ' ')}", text,
        {"sender": sender, "inbox_id": entry_id, **clean_refs}, f"inbox:{sender}:{clean_kind}:{text}")
    store.log_decision({"thread": "BOARD", "decision": "super-inbox", "source": sender, "kind": clean_kind,
                        "severity": clean_sev, "escalated": escalated, "message": textrules.short(text, 200),
                        **({"at": now} if now else {})})
    store.save_and_push()
    return {"accepted": True, "id": entry_id, "sender": sender, "severity": clean_sev, "escalated": escalated}


def get_feed(*, limit: int = 20, tier: int | None = None, include_counterfactuals: bool = False,
             critical_only: bool = False) -> dict[str, Any]:
    """The escalations Super was told, newest first (tier and include_counterfactuals: accepted for old callers)."""
    bound = max(1, min(int(limit), MAX_FEED_ITEMS))
    with store.lock:
        box = _box_locked()
        feed = [copy.deepcopy(i) for i in reversed(box["feed"]) if isinstance(i, dict)]
        pending = len(box["pending"])
        last = str(box.get("lastCheckinAt") or "")
    if critical_only:
        feed = [i for i in feed if i.get("severity") == "critical"]
    return {"mode": "daemon", "feed": feed[:bound], "pending": pending, "last_checkin_at": last,
            "critical_count": sum(1 for i in feed if i.get("severity") == "critical")}


# ---- the daemon check-in

def fleet_snapshot() -> dict[str, Any]:
    """Counts only, never transcripts: threads by state, open escalation cards, waiting permission cards, quota."""
    try:
        cards = result_cards.list_cards(status="open", limit=500)
    except Exception:
        cards = []
    try:
        accounts = (quota.view() or {}).get("accounts") or {}
    except Exception:
        accounts = {}
    with store.lock:
        counts = {"working": 0, "need": 0, "done": 0}
        for tid, t in (store.state.get("threads") or {}).items():
            if tid in config.ORCH_LIKE or not isinstance(t, dict):
                continue
            st = str(t.get("status") or "")
            key = "working" if t.get("run") == "running" or st == "working" else st
            if key in counts:
                counts[key] += 1
        perms = sum(1 for p in store.state.get("permissions") or [] if isinstance(p, dict) and p.get("state") == "waiting")
    low = sorted(str(a) for a, i in accounts.items() if isinstance(i, dict)
                 and (i.get("out") or str(i.get("level") or "") in ("red", "out")))
    return {"threads": counts, "escalation_cards": sum(1 for c in cards if c.get("kind") in ("escalation", "failure", "paused")),
            "permission_cards": perms, "quota_low": low}


def _busy_locked() -> bool:
    t = store.state["threads"].get(SUPER_ID) or {}
    return (SUPER_ID in store.procs or t.get("run") == "running"
            or any(isinstance(m, dict) and m.get("thread") == SUPER_ID and m.get("state") in ("queued", "running")
                   for m in store.state["messages"]))


def tick(*, force: bool = False, force_digest: bool = False, now_s: float | None = None) -> dict[str, Any]:
    """One daemon check-in. Sent only while Super is idle, when the interval passed (or force) and escalations wait or
    the snapshot changed since the last one. Returns {"sent": bool, "reason": ...}."""
    from . import threads
    force = force or force_digest
    ensure_super()
    now_s = time.time() if now_s is None else now_s
    snap = fleet_snapshot()
    with store.lock:
        box = _box_locked()
        if _busy_locked():
            return {"sent": False, "reason": "busy"}
        if not force and "lastCheckinS" not in box:
            box["lastCheckinS"] = now_s          # the first check-in comes one interval after the board started
            return {"sent": False, "reason": "not due"}
        if not force and now_s - float(box.get("lastCheckinS") or 0) < heartbeat_s():
            return {"sent": False, "reason": "not due"}
        by_id = {i.get("id"): i for i in box["feed"] if isinstance(i, dict)}
        items = [by_id[i] for i in box["pending"] if i in by_id]
        sig = hashlib.sha256(json.dumps(snap, sort_keys=True).encode()).hexdigest()[:16]
        if not force and not items and sig == box.get("lastSig"):
            box["lastCheckinS"] = now_s          # unchanged: no model call, no message
            return {"sent": False, "reason": "unchanged"}
    th = snap["threads"]
    lines = [f"Daemon check-in: {th['working']} working, {th['need']} waiting, {th['done']} done; "
             f"{snap['escalation_cards']} open escalation cards, {snap['permission_cards']} waiting permission cards"
             + (f"; quota low: {', '.join(snap['quota_low'])}" if snap["quota_low"] else "") + "."]
    lines += [f"- escalation: {i['title']}: {i['message']}" for i in items]
    lines.append("Act on what is yours, bring the owner only what the policy keeps for them; "
                 "if nothing needs the owner, answer in one short line.")
    msg = threads.enqueue(SUPER_ID, "\n".join(lines), by_orch=True, orch_kind=CHECKIN_KIND,
                          eligible=lambda: not _busy_locked())
    if msg is None:
        return {"sent": False, "reason": "busy"}
    with store.lock:
        box = _box_locked()
        box.update(lastCheckinS=now_s, lastCheckinAt=store.now(), lastSig=sig)
        sent_ids = {i["id"] for i in items}
        box["pending"] = [i for i in box["pending"] if i not in sent_ids]
    store.save_and_push()
    return {"sent": True, "reason": "check-in", "message": str(msg.get("id") or ""), "escalations": len(items)}


def periodic_tick() -> dict[str, Any] | None:
    """orch.WATCHES hook: the daemon. tick() decides whether anything goes out."""
    res = tick()
    return res if res.get("sent") else None


# ---- the chat: SUPER's own messages, for the left panel (GET/POST /api/super/chat)

def set_full_screen(enabled: bool) -> None:
    with store.lock:
        _box_locked()["fullScreen"] = enabled
    store.save_and_push()


def get_chat(*, limit: int = 60, fork: str = "") -> dict[str, Any]:
    """Super's conversation: the owner's messages and Super's answers, a check-in as one short board line."""
    if fork:
        raise KeyError(fork)                 # forks are gone: one chat, like ORCH's
    bound = max(1, min(int(limit), MAX_CHAT_TURNS))
    with store.lock:
        t = copy.deepcopy(store.state["threads"].get(SUPER_ID) or {})
        msgs = [m for m in store.state["messages"] if isinstance(m, dict) and m.get("thread") == SUPER_ID
                and m.get("state") != "deleted"]
        full = _box_locked().get("fullScreen", False) is True
        busy = _busy_locked()
    turns: list[dict[str, Any]] = []
    for m in msgs:
        board = m.get("orch_kind") == CHECKIN_KIND or (m.get("by_orch") and m.get("principal") != "user")
        turns.append({"role": "board" if board else "user", "id": m.get("id"), "at": m.get("at"),
                      "text": str(m.get("text") or "").split("\n", 1)[0] if board else str(m.get("text") or "")})
        if m.get("state") == "answered" and m.get("answer"):
            turns.append({"role": "super", "id": m.get("id"), "at": m.get("answeredAt") or m.get("at"),
                          "text": str(m.get("answer"))})
        elif m.get("state") == "running":
            turns.append({"role": "super", "id": m.get("id"), "at": m.get("at"), "live": True,
                          "text": str(m.get("live") or "working…")})
        elif m.get("state") in ("failed", "stopped"):
            turns.append({"role": "super", "id": m.get("id"), "at": m.get("answeredAt") or m.get("at"),
                          "text": str(m.get("answer") or m.get("state"))})
    return {"thread": SUPER_ID, "engine": t.get("engine", ""), "run": t.get("run", "idle"), "busy": busy,
            "fullScreen": full, "messages": turns[-bound:], "pending_escalations": get_feed(limit=1)["pending"]}


def post_chat(text: Any, *, actor: str = "user", fork: str = "") -> dict[str, Any]:
    """The owner's message to Super: queued on the SUPER thread like any message the page sends to ORCH."""
    from . import threads
    if fork:
        raise KeyError(fork)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("type a message first")
    ensure_super()
    msg = threads.enqueue(SUPER_ID, text.strip(), principal="user" if actor in ("user", "you") else str(actor))
    return {"ok": msg is not None, "id": str((msg or {}).get("id") or ""), "chat": get_chat()}
