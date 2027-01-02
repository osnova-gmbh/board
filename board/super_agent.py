"""Native `Super` Executive Supervisor Agent v1 (super-agent-architecture.md).

`Super` sits above 1..N orchestrators (base + scoped batch orchestrators),
aggregates compact structured telemetry across orchestrators, threads, open
Result Cards, quota windows, and fleet health (strict upward isolation: zero
raw agent transcripts), filters out high-frequency ORCH chatter, and emits few
calm human-readable executive digest and Tier 2 escalation items.

Modes:
- `"shadow"`: evaluates every candidate Tier 0/1/2 decision and
  logs structured counterfactual decisions without mutating Board state.
- `"active"`: executes safe Tier 0 auto-resolve actions (auto-retiring finished
  scoped orchestrators, settling open turn_result cards on closed threads) while
  keeping Tier 2 escalations surfaced cleanly for the human operator.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from typing import Any, Literal

from . import config, federation, fleet, holds, multi_orch, quota, result_cards, status, store, super_engine, super_playbook, textrules

MODES = ("shadow", "active")
SuperMode = Literal["shadow", "active"]

MAX_FEED_ITEMS = 100
MAX_COUNTERFACTUALS = 500
PERIODIC_INTERVAL_S = 300.0

# High-frequency internal ORCH chatter suppressed from the human executive feed.
ORCH_NOISE_DECISIONS = frozenset({
    "events",
    "re-ask",
    "not-repeated",
    "button-dropped",
    "continue-after-restart",
    "handoff",
    "rest",
    "batch-assign",
    "batch-leave",
    "message-sent",
    "restart-note-dropped",
})

# The queued ORCH events that are chatter. Every other kind queued for an orchestrator (ask-user, pause, complete,
# park) is a delegated decision it still has to act on, never noise, in ORCH's queue and in a scoped one alike.
ORCH_NOISE_EVENTS = frozenset({"rest", "handoff", "waits"})

_last_periodic_mono = 0.0


def _box_locked() -> dict[str, Any]:
    box = store.state.setdefault("superAgent", {})
    if not isinstance(box, dict):
        box = {}
        store.state["superAgent"] = box
    if box.get("mode") not in MODES:
        box["mode"] = "active" if "mode" not in box else "shadow"
    box.setdefault("modeChangedAt", store.now())
    box.setdefault("modeChangedBy", "board")
    box.setdefault("lastTickAt", "")
    box.setdefault("tickCount", 0)
    box.setdefault("noiseFilteredTotal", 0)
    box.setdefault("lastDigestFingerprint", "")
    if not isinstance(box.get("feed"), list):
        box["feed"] = []
    if not isinstance(box.get("counterfactuals"), list):
        box["counterfactuals"] = []
    if not isinstance(box.get("orchInbox"), list):
        box["orchInbox"] = []
    if not isinstance(box.get("chat"), list):
        box["chat"] = []
    box.setdefault("settledNeedsYouTotal", 0)
    return box


def get_mode() -> SuperMode:
    with store.lock:
        mode = str(_box_locked().get("mode") or "shadow")
        return "active" if mode == "active" else "shadow"


def set_mode(mode: str, *, actor: str = "user") -> dict[str, Any]:
    cleaned = str(mode or "").strip().lower()
    if cleaned not in MODES:
        raise ValueError("mode must be 'shadow' or 'active'")
    with store.lock:
        box = _box_locked()
        previous = str(box["mode"])
        changed = previous != cleaned
        box["mode"] = cleaned
        if changed:
            box["modeChangedAt"] = store.now()
            box["modeChangedBy"] = actor
        out = {
            "mode": cleaned,
            "previous": previous,
            "changed": changed,
            "changed_at": str(box["modeChangedAt"]),
            "changed_by": str(box["modeChangedBy"]),
        }
    if changed:
        store.log_decision({
            "thread": "BOARD",
            "decision": "super-mode-changed",
            "source": actor,
            "from": previous,
            "to": cleaned,
        })
        store.save_and_push()
    return out


def _safe_quota_rollup() -> dict[str, Any]:
    try:
        qview = quota.view()
    except Exception:
        return {"worst_level": "green", "accounts": {}, "red": [], "yellow": [], "out": []}
    accounts = qview.get("accounts") if isinstance(qview, dict) else {}
    if not isinstance(accounts, dict):
        accounts = {}
    rank_map = {"green": 0, "yellow": 1, "red": 2, "out": 3}
    worst = "green"
    red: list[str] = []
    yellow: list[str] = []
    out_accs: list[str] = []
    compact: dict[str, str] = {}
    for acc, info in accounts.items():
        if not isinstance(info, dict):
            continue
        lvl = str(info.get("level") or "green").lower()
        if info.get("out"):
            lvl = "out"
        compact[str(acc)] = lvl
        if rank_map.get(lvl, 0) > rank_map.get(worst, 0):
            worst = lvl
        if lvl == "out":
            out_accs.append(str(acc))
        elif lvl == "red":
            red.append(str(acc))
        elif lvl == "yellow":
            yellow.append(str(acc))
    return {"worst_level": worst, "accounts": compact, "red": sorted(red), "yellow": sorted(yellow), "out": sorted(out_accs)}


def _safe_fleet_rollup() -> dict[str, Any]:
    """Registry machines merged with the live federated nodes (by name), so Super sees every board of a fleet."""
    machines: dict[str, str] = {}
    try:
        db_path = config.STATE_FILE.with_name("board.db")
        if db_path.exists():
            for m in fleet.Registry(db_path).all():
                machines[str(m.get("name"))] = str(m.get("state") or "")
    except Exception as exc:
        print(f"super fleet registry: {type(exc).__name__}: {exc}", flush=True)
    out: dict[str, Any] = {}
    try:
        view = federation.fleet_view()
        if view.get("role") in ("master", "hybrid"):
            for n in view.get("nodes") or []:
                machines[str(n.get("board"))] = "healthy" if n.get("healthy") else "unhealthy"
            out = {"federated_role": view.get("role"), "federated_nodes": list(view.get("nodes") or []),
                   "federated_summary": dict(view.get("summary") or {})}
    except Exception:
        out = {}
    unhealthy = sorted(n for n, st in machines.items() if st == "unhealthy")
    healthy = sum(1 for st in machines.values() if st == "healthy")
    return {"total": len(machines), "healthy": healthy, "unhealthy": unhealthy, **out}


OPEN_CARD_LIMIT = 200


def _safe_open_cards() -> list[dict[str, Any]] | None:
    """Open cards for the rollup: what needs a human (escalation, failure, paused) comes before turn results,
    so a flood of the latter never pushes an escalation past the limit."""
    try:
        cards = result_cards.list_cards(status="open", limit=500)
    except Exception as exc:
        logging.warning("Super card read unavailable: %s", type(exc).__name__)
        return None
    urgent = {"escalation": 0, "failure": 1, "paused": 2}
    cards = sorted(cards, key=lambda c: urgent.get(str(c.get("kind")), 3))     # stable: newest first within a kind
    return cards[:OPEN_CARD_LIMIT]


def _ev_key(prefix: str, e: dict[str, Any]) -> str:
    return f"{prefix}:{e.get('thread')}:{e.get('decision')}:{e.get('at')}:{e.get('line') or e.get('message') or ''}"


def _orch_noise_keys() -> set[str]:
    """Identities of the high-frequency ORCH chatter currently queued or recently logged (kept tucked away from the
    human feed). The same item (also when it is mirrored into a scoped inbox) has one key, so it counts once."""
    keys: set[str] = set()
    with store.lock:
        pending = (store.state.get("orchEvents") or {}).get("pending") or []
        keys.update(_ev_key("ev", e) for e in pending
                    if isinstance(e, dict) and str(e.get("decision") or "") in ORCH_NOISE_EVENTS)
        for oid, rec in (store.state.get("orchestrators") or {}).items():
            if oid != multi_orch.BASE_ID and isinstance(rec, dict):
                keys.update(_ev_key("ev", e) for e in rec.get("pending_events") or []
                            if isinstance(e, dict) and str(e.get("decision") or "") in ORCH_NOISE_EVENTS)
    try:
        recent = store.recent_decisions("ORCH", 50)
        keys.update(_ev_key("dec", d) for d in recent if isinstance(d, dict) and str(d.get("decision") or "") in ORCH_NOISE_DECISIONS)
    except Exception as exc:
        logging.getLogger(__name__).debug("could not inspect recent ORCH decisions: %s", type(exc).__name__)
    return keys


def _count_orch_noise() -> int:
    return len(_orch_noise_keys())


URGENT_CARD_KINDS = ("escalation", "failure", "paused")


def _urgent_card_tids(cards: list[dict[str, Any]] | None) -> set[str] | None:
    """Threads with an open escalation, failure or paused Result Card: those stay the user's."""
    if cards is None:
        return None
    return {str(c.get("thread_id") or "") for c in cards if c.get("kind") in URGENT_CARD_KINDS}


def _waiting_perm_tids_locked() -> set[str]:
    return {str(p.get("thread")) for p in store.state.get("permissions") or []
            if isinstance(p, dict) and p.get("state") in ("waiting", "deciding")}


def _own_messages_locked() -> dict[str, list[dict[str, Any]]]:
    own: dict[str, list[dict[str, Any]]] = {}
    for m in store.state.get("messages") or []:
        if isinstance(m, dict) and isinstance(m.get("thread"), str):
            own.setdefault(m["thread"], []).append(m)
    return own


def _routine_settleable_locked(tid: str, t: Any, msgs: list[dict[str, Any]], waiting_perm_tids: set[str],
                               urgent_card_tids: set[str] | None) -> bool:
    """A "Needs You" thread Super may settle: finished and idle, no permission card, the bulk accept's own rule holds
    (so a question to the user, a review or probe and an open need are never touched), no blocked start, no hard hold
    and no open escalation/failure/paused card. Called under store.lock."""
    if not isinstance(t, dict) or tid == multi_orch.BASE_THREAD or t.get("status") != "need":
        return False
    if t.get("complete") is not True or t.get("run") == "running":
        return False
    if urgent_card_tids is None or tid in waiting_perm_tids or tid in urgent_card_tids:
        return False
    start_when = t.get("startWhen")
    if isinstance(start_when, dict) and start_when.get("blocked"):
        return False
    if holds.hard_reason(t):
        return False
    try:
        tab = status.board_tab(t, msgs, store.state.get("permissions") or [])
        return tab == "need" and status.bulk_acceptable(tid, t, msgs, waiting_perm_tids, "need")
    except Exception as exc:
        logging.getLogger(__name__).debug("needs-you triage skipped %s: %s", tid, type(exc).__name__)
        return False


def _needs_you_triage_locked(urgent_card_tids: set[str] | None) -> dict[str, Any]:
    waiting = _waiting_perm_tids_locked()
    own = _own_messages_locked()
    box = _box_locked()
    total, routine = 0, []
    for tid, t in (store.state.get("threads") or {}).items():
        if tid == multi_orch.BASE_THREAD or not isinstance(t, dict) or t.get("status") != "need":
            continue
        total += 1
        if _routine_settleable_locked(tid, t, own.get(tid, []), waiting, urgent_card_tids):
            routine.append(str(tid))
    return {
        "total_need": total,
        "real_escalations": total - len(routine),
        "routine_settleable": len(routine),
        "routine_ids": sorted(routine),
        "settled_by_super_total": int(box.get("settledNeedsYouTotal") or 0),
    }


def aggregate_state() -> dict[str, Any]:
    """Build a compact executive rollup across orchestrators, threads, open cards, quota, and fleet.
    Strict upward isolation: reads only structured metadata/rollups, never raw thread transcripts."""
    from . import decisions, rounds
    orchs = multi_orch.list_orchestrators(include_retired=True)
    retire_ready = multi_orch.candidates_to_retire()
    card_read = _safe_open_cards()
    open_cards = card_read or []
    quota_rollup = _safe_quota_rollup()
    fleet_rollup = _safe_fleet_rollup()
    noise_filtered = _count_orch_noise()
    urgent_card_tids = _urgent_card_tids(card_read)

    with store.lock:
        triage = _needs_you_triage_locked(urgent_card_tids)
        threads_map = store.state.get("threads") or {}
        with rounds.indexed():
            now = time.time()
            stalled = [tid for tid, t in threads_map.items() if isinstance(t, dict) and t.get("status") == "working"
                       and rounds.idle_working(tid, t, now)]
        merged = sorted({str(p.get("ref") or f"{p.get('repo')}#{p.get('number')}")
                         for t in threads_map.values() if isinstance(t, dict) and decisions.pr_merged_verified(t)
                         and isinstance(p := t.get("pr"), dict) and (p.get("ref") or p.get("number"))})
        perms = store.state.get("permissions") or []
        counts = {"total": 0, "working": 0, "need": 0, "done": 0, "complete": 0, "held": 0}
        working_ids: list[str] = []
        closed_tids: set[str] = set()
        for tid, t in threads_map.items():
            if tid == multi_orch.BASE_THREAD or not isinstance(t, dict):
                continue
            counts["total"] += 1
            st = str(t.get("status") or "")
            if st == "done":
                counts["done"] += 1
                closed_tids.add(tid)
            elif t.get("run") == "running" or st == "working":
                counts["working"] += 1
                working_ids.append(tid)
            elif st == "need":
                counts["need"] += 1
            if t.get("complete") and st != "done":
                counts["complete"] += 1
            if t.get("hold") or t.get("held"):
                counts["held"] += 1
        waiting_perms = [
            {
                "id": str(p.get("id") or ""),
                "thread": str(p.get("thread") or ""),
                "tool": str(p.get("tool") or ""),
            }
            for p in perms
            if isinstance(p, dict) and p.get("state") == "waiting"
        ]

    active_scoped = [o for o in orchs if o.get("role") == "batch" and o.get("status") in ("active", "draining")]
    retired_scoped = [o for o in orchs if o.get("role") == "batch" and o.get("status") == "retired"]
    escalation_cards = [c for c in open_cards if c.get("kind") in ("escalation", "failure", "paused")]
    stale_closed_cards = [
        c for c in open_cards
        if c.get("kind") == "turn_result" and str(c.get("thread_id") or "") in closed_tids
    ]

    return {
        "orchestrators": {
            "base_status": "active",
            "active_scoped": len(active_scoped),
            "retired_scoped": len(retired_scoped),
            "retire_ready": [str(o["orch_id"]) for o in retire_ready],
        },
        "threads": counts, "working_ids": sorted(working_ids), "stalled": sorted(stalled), "merged": merged,
        "cards": {
            "available": card_read is not None,
            "open_total": len(open_cards),
            "escalations": len(escalation_cards),
            "closable_done": len(stale_closed_cards),
            "escalation_items": [
                {
                    "card_id": str(c["card_id"]),
                    "turn_id": str(c.get("turn_id") or ""),
                    "thread_id": str(c["thread_id"]),
                    "kind": str(c["kind"]),
                }
                for c in escalation_cards
            ],
            "closable_ids": [str(c["card_id"]) for c in stale_closed_cards],
        },
        "permissions": {
            "waiting_count": len(waiting_perms),
            "waiting": waiting_perms,
        },
        "quota": quota_rollup,
        "fleet": fleet_rollup,
        "noise_filtered": noise_filtered,
        "needs_you_triage": triage,
    }


def evaluate_candidates(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive policy-tiered candidate supervisory decisions from an aggregated rollup."""
    decisions: list[dict[str, Any]] = []

    # Tier 0: Auto-retire finished scoped orchestrators.
    for oid in snapshot["orchestrators"]["retire_ready"]:
        decisions.append({
            "tier": 0,
            "action": "retire_orchestrator",
            "target": oid,
            "would_execute": True,
            "would_suppress_from_needs_you": True,
            "reason": f"all scoped threads under {oid} have finished",
            "refs": {"orch_id": oid},
        })

    # Tier 0: Auto-settle open turn_result cards on threads already closed as done.
    for cid in snapshot["cards"]["closable_ids"]:
        decisions.append({
            "tier": 0,
            "action": "settle_closed_thread_card",
            "target": cid,
            "would_execute": True,
            "would_suppress_from_needs_you": True,
            "reason": f"thread is already done; result card {cid} can be closed cleanly",
            "refs": {"card_id": cid},
        })

    # Tier 0: Settle routine "Needs You" items (finished, bulk-acceptable, asking the user nothing).
    for tid in (snapshot.get("needs_you_triage") or {}).get("routine_ids") or []:
        decisions.append({
            "tier": 0,
            "action": "settle_routine_needs_you",
            "target": tid,
            "would_execute": True,
            "would_suppress_from_needs_you": True,
            "reason": f"{tid} finished and asks nothing of the user; Needs You keeps only real escalations",
            "refs": {"thread_id": tid},
        })

    # Tier 1: Quota yellow advisory (guarded monitoring, no human interrupt).
    for acc in snapshot["quota"]["yellow"]:
        decisions.append({
            "tier": 1,
            "action": "quota_yellow_watch",
            "target": acc,
            "would_execute": True,
            "would_suppress_from_needs_you": True,
            "reason": f"{acc} quota is yellow; keep routine work routed onto greener capacity",
            "refs": {"account": acc},
        })

    # Tier 2: Quota red/out hard escalation.
    for acc in [*snapshot["quota"]["out"], *snapshot["quota"]["red"]]:
        lvl = "out" if acc in snapshot["quota"]["out"] else "red"
        decisions.append({
            "tier": 2,
            "action": "escalate_quota_pressure",
            "target": acc,
            "would_execute": False,
            "would_suppress_from_needs_you": False,
            "reason": f"{acc} quota is {lvl}; operator attention or engine rebalancing needed",
            "refs": {"account": acc, "level": lvl},
        })

    # Tier 2: Unhealthy fleet machines.
    for machine in snapshot["fleet"]["unhealthy"]:
        decisions.append({
            "tier": 2,
            "action": "escalate_fleet_unhealthy",
            "target": machine,
            "would_execute": False,
            "would_suppress_from_needs_you": False,
            "reason": f"fleet node {machine} reported unhealthy",
            "refs": {"machine": machine},
        })

    # Tier 2: Waiting permission cards (human authority gate).
    for perm in snapshot["permissions"]["waiting"]:
        pid = perm["id"]
        tid = perm["thread"]
        decisions.append({
            "tier": 2,
            "action": "escalate_permission",
            "target": pid,
            "would_execute": False,
            "would_suppress_from_needs_you": False,
            "reason": f"{tid} waits on permission ({perm['tool'] or 'approval'})",
            "refs": {"permission_id": pid, "thread_id": tid},
        })

    # Tier 2: Open escalation / failure / paused Result Cards.
    for card in snapshot["cards"]["escalation_items"]:
        decisions.append({
            "tier": 2,
            "action": "escalate_result_card",
            "target": card["card_id"],
            "would_execute": False,
            "would_suppress_from_needs_you": False,
            "reason": f"{card['thread_id']} ({card['kind']})",
            "refs": {"card_id": card["card_id"], "thread_id": card["thread_id"], "kind": card["kind"]},
        })

    return decisions


def _digest_fingerprint(mode: str, snapshot: dict[str, Any]) -> str:
    basis = {
        "mode": mode,
        "threads": snapshot["threads"],
        "orchs": snapshot["orchestrators"],
        "open_cards": snapshot["cards"]["open_total"],
        "escalations": snapshot["cards"]["escalations"],
        "waiting_perms": snapshot["permissions"]["waiting_count"],
        "quota_worst": snapshot["quota"]["worst_level"],
        "fleet_unhealthy": snapshot["fleet"]["unhealthy"],
    }
    return hashlib.sha256(json.dumps(basis, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _compose_digest(mode: str, snapshot: dict[str, Any], executed: list[dict[str, Any]], tier2_count: int) -> tuple[str, str]:
    th = snapshot["threads"]
    orchs = snapshot["orchestrators"]
    q_worst = snapshot["quota"]["worst_level"]
    unhealthy = len(snapshot["fleet"]["unhealthy"])
    noise = int(snapshot["noise_filtered"])

    if tier2_count > 0:
        title = f"{tier2_count} item(s) need your decision"
    elif th["working"] > 0:
        title = f"Board steady: {th['working']} working"
    else:
        title = "Board quiet: nothing urgent"

    parts = [
        f"{th['working']} working, {th['need']} waiting, {th['done']} done across "
        f"1 base + {orchs['active_scoped']} scoped orchestrator(s).",
    ]
    if executed:
        parts.append(f"Auto-resolved {len(executed)} routine item(s).")
    if tier2_count:
        parts.append(f"{tier2_count} Tier 2 escalation(s) require attention.")
    if q_worst != "green":
        parts.append(f"Quota pressure: {q_worst}.")
    if unhealthy:
        parts.append(f"Fleet warning: {unhealthy} node(s) unhealthy.")
    if noise > 0:
        parts.append(f"{noise} orchestrator chatter item(s) kept tucked away.")
    if mode == "shadow":
        parts.append("(Shadow mode: counterfactuals logged, no mutations applied.)")
    return title, " ".join(parts)


_tick_lock = threading.Lock()
MAX_NOISE_COUNTED = 2000


def tick(*, now: str | None = None, force_digest: bool = False) -> dict[str, Any]:
    """Run one executive Super supervisor cycle (one at a time: a manual tick and the periodic one never overlap)."""
    with _tick_lock:
        return _tick(now=now, force_digest=force_digest)


def _still_due(cand: dict[str, Any]) -> bool:
    """The candidate was found before the board moved on: act only when it still holds, read under the lock."""
    if cand["action"] == "retire_orchestrator":
        return any(c["orch_id"] == cand["target"] for c in multi_orch.candidates_to_retire())
    if cand["action"] == "settle_closed_thread_card":
        card = result_cards.get_card(str(cand["target"]))
        if not card or card.get("status") != "open":
            return False
        with store.lock:
            t = store.state["threads"].get(card["thread_id"]) or {}
            return t.get("status") == "done"
    if cand["action"] == "settle_routine_needs_you":
        urgent = _urgent_card_tids(_safe_open_cards())
        tid = str(cand["target"])
        with store.lock:
            t = store.state["threads"].get(tid)
            msgs = [m for m in store.state.get("messages") or [] if isinstance(m, dict) and m.get("thread") == tid]
            return _routine_settleable_locked(tid, t, msgs, _waiting_perm_tids_locked(), urgent)
    return True


def _settle_needs_you_thread(tid: str, *, actor: str = "super", stamp: str = "") -> bool:
    """Close one routine "Needs You" thread as accepted, the way the page's bulk accept does, and settle its open
    turn_result cards. Re-checks every safety rule under the lock first. True when it closed the thread."""
    from . import cloudend, cycle, grants          # late: they import modules that import this one
    urgent = _urgent_card_tids(_safe_open_cards())
    with store.lock:
        t = store.state["threads"].get(tid)
        msgs = [m for m in store.state.get("messages") or [] if isinstance(m, dict) and m.get("thread") == tid]
        if not isinstance(t, dict) or not _routine_settleable_locked(tid, t, msgs, _waiting_perm_tids_locked(), urgent):
            return False
        cycle.close(tid, t, "super", True, actor)
        store.invalidate_decision(t)
        t.update(status="done", outcome="accepted", doneBy=actor, complete=False, updated=store.now())
        t.pop("snoozeUntil", None)
        t.pop("parked", None)
        grants.closed(t)
        box = _box_locked()
        box["settledNeedsYouTotal"] = int(box.get("settledNeedsYouTotal") or 0) + 1
    settled_cards: list[str] = []
    try:
        for card in result_cards.list_cards(thread_id=tid, status="open", limit=100):
            if card.get("kind") != "turn_result":
                continue
            try:
                result_cards.settle_card(str(card["card_id"]), action_id="auto_close", actor=actor,
                                         note="routine Needs You item settled by Super", status="settled",
                                         at=stamp or None)
                settled_cards.append(str(card["card_id"]))
            except (KeyError, ValueError, result_cards.CardAlreadySettledError):
                pass
    except Exception as exc:
        logging.getLogger(__name__).debug("could not settle cards of %s: %s", tid, type(exc).__name__)
    store.log_decision({
        "thread": tid,
        "decision": "super-settle-needs-you",
        "source": actor,
        "reason": "finished, bulk-acceptable and asking the user nothing: settled so Needs You keeps real escalations",
        "cards": settled_cards,
    })
    store.save_and_push(tids=[tid])
    try:
        cloudend.end(tid)
    except Exception as exc:
        logging.getLogger(__name__).debug("cloud end after settle %s: %s", tid, type(exc).__name__)
    return True


def settle_routine_needs_you(*, actor: str = "super") -> list[str]:
    """Settle every routine "Needs You" thread now (the user's explicit order through Super's chat, any mode)."""
    snapshot = aggregate_state()
    done: list[str] = []
    for tid in snapshot["needs_you_triage"]["routine_ids"]:
        if _settle_needs_you_thread(str(tid), actor=actor):
            done.append(str(tid))
    return done


def _already_asked(tid: str, turn: str) -> bool:
    """A card and the decision made from the same message describe one owner question."""
    for row in reversed(store.recent_decisions(tid, store.INDEX_KEEP)):
        if row.get("decision") != "ask-user":
            continue
        inputs = row.get("inputs")
        run = inputs.get("run") if isinstance(inputs, dict) else None
        if (run or row.get("messageId")) == turn:
            return True
    return False


def _tick(*, now: str | None = None, force_digest: bool = False) -> dict[str, Any]:
    stamp = now or store.now()
    mode = get_mode()
    executed = super_engine.settle_waiting() if mode == "active" else []
    snapshot = aggregate_state()
    candidates = evaluate_candidates(snapshot)

    counterfactuals_added: list[dict[str, Any]] = []
    new_feed_items: list[dict[str, Any]] = []

    if mode == "active":
        for cand in candidates:
            if cand["tier"] != 0 or not cand["would_execute"]:
                continue
            act = cand["action"]
            if not _still_due(cand):
                continue
            if act == "retire_orchestrator":
                try:
                    multi_orch.retire(
                        str(cand["target"]),
                        reason="auto-retired by Super: all scoped threads finished",
                        actor="super",
                        now=stamp,
                    )
                    executed.append({**cand, "executed": True, "at": stamp})
                except (KeyError, ValueError):
                    pass
            elif act == "settle_closed_thread_card":
                try:
                    result_cards.settle_card(
                        str(cand["target"]),
                        action_id="auto_close",
                        actor="super",
                        note="thread already closed as done",
                        status="settled",
                        at=stamp,
                    )
                    executed.append({**cand, "executed": True, "at": stamp})
                except (KeyError, ValueError, result_cards.CardAlreadySettledError):
                    pass
            elif act == "settle_routine_needs_you":
                if _settle_needs_you_thread(str(cand["target"]), actor="super", stamp=stamp):
                    executed.append({**cand, "executed": True, "at": stamp})
        if executed:
            # Refresh rollup after active Tier 0 actions so the calm digest reflects post-action state.
            snapshot = aggregate_state()

    tier2 = [c for c in candidates if c["tier"] == 2 and
             (mode == "shadow" or c["action"] not in ("escalate_quota_pressure", "escalate_fleet_unhealthy"))]
    digest_fp = _digest_fingerprint(mode, snapshot)
    digest_title, digest_msg = _compose_digest(mode, snapshot, executed, len(tier2))

    noise_keys = _orch_noise_keys()
    with store.lock:
        box = _box_locked()
        tick_num = int(box.get("tickCount") or 0) + 1
        box["tickCount"] = tick_num
        box["lastTickAt"] = stamp
        counted = [str(k) for k in box.get("noiseCounted") or []]
        seen_keys = set(counted)
        fresh = [k for k in sorted(noise_keys) if k not in seen_keys]
        box["noiseFilteredTotal"] = int(box.get("noiseFilteredTotal") or 0) + len(fresh)
        box["noiseCounted"] = (counted + fresh)[-MAX_NOISE_COUNTED:]

        if mode == "shadow":
            cf_list: list[dict[str, Any]] = box["counterfactuals"]
            for cand in candidates:
                entry = {
                    "id": f"cf_{uuid.uuid4().hex[:10]}",
                    "at": stamp,
                    "tick": tick_num,
                    "mode": "shadow",
                    "tier": cand["tier"],
                    "action": cand["action"],
                    "target": cand["target"],
                    "would_execute": bool(cand["would_execute"]),
                    "would_suppress_from_needs_you": bool(cand["would_suppress_from_needs_you"]),
                    "reason": cand["reason"],
                    "executed": False,
                }
                cf_list.append(entry)
                counterfactuals_added.append(entry)
            if len(cf_list) > MAX_COUNTERFACTUALS:
                del cf_list[:-MAX_COUNTERFACTUALS]

        feed_list: list[dict[str, Any]] = box["feed"]
        # Only the previous tick defines standing alerts. A cleared blocker can recur.
        existing_fps = set(box.get("standingAlerts", [item.get("fingerprint") for item in feed_list]))
        # Before standingAlerts, card fingerprints included the now-omitted title.
        previous_cards = {item["refs"]["card_id"] for item in feed_list
                          if item.get("fingerprint") in existing_fps and (item.get("refs") or {}).get("card_id")}
        standing = []
        card_fps = []

        # Surface Tier 2 escalations calmly (deduplicated so repeated ticks stay quiet).
        for esc in tier2:
            efp = hashlib.sha256(f"esc:{esc['action']}:{esc['target']}:{esc['reason']}".encode()).hexdigest()[:16]
            standing.append(efp)
            if esc["action"] == "escalate_result_card":
                card_fps.append(efp)
                if esc["target"] in previous_cards:
                    continue
            if efp not in existing_fps:
                item = {
                    "id": f"sf_{uuid.uuid4().hex[:10]}",
                    "at": stamp,
                    "kind": "escalation",
                    "tier": 2,
                    "mode": mode,
                    "title": textrules.short(esc["action"].replace("_", " ").capitalize(), 80),
                    "message": textrules.short(esc["reason"], 240),
                    "refs": esc.get("refs") or {},
                    "fingerprint": efp,
                }
                feed_list.append(item)
                new_feed_items.append(item)
                existing_fps.add(efp)

        if snapshot["cards"]["available"]:
            box["standingCardAlerts"] = card_fps
        else:
            # Only a successful read can clear a card. Older state has one combined list.
            retained = box.get("standingCardAlerts", existing_fps)
            standing.extend(sorted(set(retained).difference(standing, {None})))
        box["standingAlerts"] = standing
        # Emit one calm digest when state materially changed (or explicitly forced).
        changed = box.get("lastDigestFingerprint") != digest_fp
        if mode == "active":
            facts, changes = super_engine.delta(snapshot, box.get("reported", {}), executed, len(new_feed_items))
            box["reported"] = facts
            changed = bool(changes)
            digest_title, digest_msg = "Board changes", " · ".join(changes) or "No changes."
        if force_digest or changed:
            digest_item = {
                "id": f"sf_{uuid.uuid4().hex[:10]}",
                "at": stamp,
                "kind": "digest",
                "tier": 2 if tier2 else (1 if snapshot["quota"]["worst_level"] != "green" else 0),
                "mode": mode,
                "title": digest_title,
                "message": digest_msg,
                "metrics": {
                    "working": snapshot["threads"]["working"],
                    "need": snapshot["threads"]["need"],
                    "done": snapshot["threads"]["done"],
                    "active_scoped_orchs": snapshot["orchestrators"]["active_scoped"],
                    "open_cards": snapshot["cards"]["open_total"],
                    "tier2_escalations": len(tier2),
                    "noise_filtered": snapshot["noise_filtered"],
                },
                "refs": {},
                "fingerprint": digest_fp,
            }
            feed_list.append(digest_item)
            new_feed_items.append(digest_item)
            box["lastDigestFingerprint"] = digest_fp

        if len(feed_list) > MAX_FEED_ITEMS:
            del feed_list[:-MAX_FEED_ITEMS]

    # Permissions already count directly. A result card may mirror an ask-user
    # decision, but an unattended failure or pause alone is an automated event.
    if mode == "active":
        turns = {c["card_id"]: c["turn_id"] for c in snapshot["cards"]["escalation_items"]}
        for item in new_feed_items:
            refs = item["refs"]
            if item["kind"] != "escalation" or "permission_id" in refs:
                continue
            tid = refs.get("thread_id") or "BOARD"
            turn = turns.get(refs.get("card_id"))
            if turn and _already_asked(tid, turn):
                continue
            store.log_decision({"thread": tid, "decision": "super-escalation",
                                "kind": "super", "source": "super", "id": item["id"]})
    if mode == "shadow" and counterfactuals_added:
        store.log_decision({
            "thread": "BOARD",
            "decision": "super-shadow",
            "source": "super",
            "tick": tick_num,
            "counterfactuals": len(counterfactuals_added),
            "would_auto_resolve": sum(1 for c in counterfactuals_added if c["would_execute"]),
            "would_escalate": sum(1 for c in counterfactuals_added if c["tier"] == 2),
        })
    elif executed:
        store.log_decision({
            "thread": "BOARD",
            "decision": "super-action",
            "source": "super",
            "tick": tick_num,
            "executed": [{"action": e["action"], "target": e["target"]} for e in executed],
        })
    store.save_and_push()

    return {
        "mode": mode,
        "tick": tick_num,
        "at": stamp,
        "summary": snapshot,
        "executed": executed,
        "counterfactuals": counterfactuals_added,
        "emitted": new_feed_items,
        "noise_filtered": snapshot["noise_filtered"],
    }


MAX_ESCALATION_FINGERPRINTS = 1000


def record_escalation(thread_id: str, title: str, summary: str, reason: str, fingerprint: str) -> bool:
    """Surface one genuine blocker found outside the tick (the zombie reconciler) as a Tier 2 escalation in Super's
    executive feed. Deduplicated by fingerprint for good (not only within the recent feed), so a blocker that stays is
    reported once. Works the same in shadow and active mode and changes nothing but the feed. Returns whether it was
    new."""
    from .decision_models import redact
    title = super_engine.mask_home(redact(str(title or thread_id)))
    summary = super_engine.mask_home(redact(str(summary or "")))
    reason = super_engine.mask_home(redact(str(reason or "")))
    fp = hashlib.sha256(f"ext:{fingerprint}".encode()).hexdigest()[:16]
    with store.lock:
        box = _box_locked()
        known = [str(x) for x in box.get("escalationFingerprints") or []]
        if fp in known or any(str(item.get("fingerprint") or "") == fp for item in box["feed"]):
            return False
        box["feed"].append({
            "id": f"sf_{uuid.uuid4().hex[:10]}",
            "at": store.now(),
            "kind": "escalation",
            "tier": 2,
            "mode": str(box["mode"]),
            "title": textrules.short(title, 80),
            "message": textrules.short(summary, 240),
            "refs": {"thread_id": str(thread_id), "reason": reason},
            "fingerprint": fp,
        })
        if len(box["feed"]) > MAX_FEED_ITEMS:
            del box["feed"][:-MAX_FEED_ITEMS]
        box["escalationFingerprints"] = [*known, fp][-MAX_ESCALATION_FINGERPRINTS:]
    store.log_decision({
        "thread": str(thread_id),
        "decision": "super-escalation",
        "source": "super",
        "kind": "super", "category": reason,
    })
    return True


def record_metrics_feedback(report_id: str, title: str, summary: str, recommendations: list[dict[str, Any]],
                            fingerprint: str) -> bool:
    """Surface one post-release metrics evaluation (board/metrics_feedback.py) in Super's executive feed: what moved
    which KPI and the top recommendations. Deduplicated by fingerprint for good, like record_escalation; changes nothing
    but the feed. Returns whether it was new."""
    fp = hashlib.sha256(f"metrics:{fingerprint}".encode()).hexdigest()[:16]
    recs = [
        {"priority": str(r.get("priority") or ""), "kpi": str(r.get("kpi") or ""),
         "action": textrules.short(str(r.get("action") or ""), 240),
         "threads": [str(t) for t in (r.get("threads") or [])][:5]}
        for r in (recommendations or [])[:5] if isinstance(r, dict)
    ]
    with store.lock:
        box = _box_locked()
        known = [str(x) for x in box.get("escalationFingerprints") or []]
        if fp in known or any(str(item.get("fingerprint") or "") == fp for item in box["feed"]):
            return False
        box["feed"].append({
            "id": f"sf_{uuid.uuid4().hex[:10]}",
            "at": store.now(),
            "kind": "metrics_feedback",
            "tier": 1,
            "mode": str(box["mode"]),
            "title": textrules.short(str(title or report_id), 80),
            "message": textrules.short(str(summary or ""), 240),
            "refs": {"report_id": str(report_id), "recommendations": recs},
            "fingerprint": fp,
        })
        if len(box["feed"]) > MAX_FEED_ITEMS:
            del box["feed"][:-MAX_FEED_ITEMS]
        box["escalationFingerprints"] = [*known, fp][-MAX_ESCALATION_FINGERPRINTS:]
    store.log_decision({
        "thread": "ORCH",
        "decision": "super-metrics-feedback",
        "source": "super",
        "reason": textrules.short(str(summary or ""), 240),
        "report": str(report_id),
    })
    return True


def retire_watch() -> list[str]:
    """The board's own auto-retire of finished scoped orchestrators, which Super's shadow mode must not bypass:
    in shadow the retire is only a counterfactual, in active mode it is done."""
    if get_mode() != "active":
        return []
    return multi_orch.watch()


def periodic_tick() -> dict[str, Any] | None:
    """Rate-limited watch hook for Board's events_loop (runs calmly every PERIODIC_INTERVAL_S)."""
    global _last_periodic_mono
    now_mono = time.monotonic()
    if now_mono - _last_periodic_mono < PERIODIC_INTERVAL_S:
        return None
    _last_periodic_mono = now_mono
    result = tick()
    if result["mode"] == "active":
        threading.Thread(target=_control_round, args=(result["summary"],), daemon=True).start()
    return result


_control_lock = threading.Lock()


def _control_round(snapshot: dict[str, Any]) -> None:
    if not _control_lock.acquire(False):
        return
    try:
        now = time.time()
        with store.lock:
            box = _box_locked()
            if box["mode"] != "active" or now - box.get("controlAt", 0) < super_engine.CONTROL_SECONDS:
                return
            previous = box.get("controlState")
            state = super_engine.compact(snapshot)
            box["controlAt"] = now
            box["controlState"] = state
            memory = copy.deepcopy(box.get("delegations", {}))
        receipts = {}
        if state != previous:
            choice, _ = super_engine.ENGINE.think(state, memory=memory)
            receipts = super_engine.sweep(choice)
        if receipts:
            store.log_decision({"thread": "BOARD", "decision": "super-recovery", "source": "super",
                                "receipts": receipts})
        store.save_and_push()
    finally:
        _control_lock.release()


def _is_critical_item(item: dict[str, Any]) -> bool:
    """A Tier 2 item that asks the user for something (never a digest, however worried it reads)."""
    return int(item.get("tier", 0) or 0) == 2 and str(item.get("kind") or "") != "digest"


def get_feed(
    *,
    limit: int = 20,
    tier: int | None = None,
    include_counterfactuals: bool = False,
    critical_only: bool = False,
) -> dict[str, Any]:
    """Read the calm human-readable Super feed and rollup metrics. critical_only: only the Tier 2 escalations."""
    bound = max(1, min(int(limit), MAX_FEED_ITEMS))
    with store.lock:
        box = _box_locked()
        raw_feed = list(reversed(box["feed"]))
        critical_count = sum(1 for item in raw_feed if isinstance(item, dict) and _is_critical_item(item))
        if tier is not None:
            raw_feed = [item for item in raw_feed if int(item.get("tier", 0)) == tier]
        if critical_only:
            raw_feed = [item for item in raw_feed if _is_critical_item(item)]
        feed_out = copy.deepcopy(raw_feed[:bound])
        out: dict[str, Any] = {
            "mode": str(box["mode"]),
            "last_tick_at": str(box.get("lastTickAt") or ""),
            "tick_count": int(box.get("tickCount") or 0),
            "noise_filtered": int(box.get("noiseFilteredTotal") or 0),
            "critical_count": critical_count,
            "feed": feed_out,
        }
        if include_counterfactuals:
            out["counterfactuals"] = copy.deepcopy(list(reversed(box["counterfactuals"]))[:bound])
    out["summary"] = aggregate_state()
    out["needs_you_triage"] = out["summary"]["needs_you_triage"]
    return out


# ---- Orchestrator-only intake: Super hears orchestrators, never worker threads directly.

MAX_ORCH_INBOX = 200
MAX_CHAT_TURNS = 200
SEVERITIES = ("info", "warning", "critical")
INBOX_REFUSAL = "Super accepts messages only from orchestrators, never directly from worker threads"
_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def orchestrator_sender(sender_id: str) -> str:
    """The canonical sender when sender_id names an orchestrator ("ORCH" for the base, a live scoped orch id, or
    "BOARD" for the board's own escalations); "" for anyone else (a worker thread, an unknown or retired id)."""
    sid = str(sender_id or "").strip()
    if sid in (multi_orch.BASE_THREAD, multi_orch.BASE_ID):
        return multi_orch.BASE_THREAD
    if sid == "BOARD":
        return "BOARD"
    with store.lock:
        is_thread = sid in (store.state.get("threads") or {})
    if not sid or is_thread:
        return ""                                      # a thread id is a worker thread's, whatever it looks like
    rec = multi_orch.get_orchestrator(sid)
    if rec and rec.get("role") == "batch" and rec.get("status") in ("active", "draining"):
        return sid
    return ""


def ingest_orchestrator_message(
    sender_id: str,
    message: str,
    *,
    kind: str = "report",
    severity: str = "info",
    refs: dict[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Take one report from an orchestrator into Super's inbox. PermissionError for any sender that is no
    orchestrator (worker threads above all), ValueError for a malformed report. Routine reports (info, warning) are
    only counted as filtered noise; a critical one becomes a Tier 2 escalation in the user's feed."""
    sender = orchestrator_sender(sender_id)
    if not sender:
        store.log_decision_once({"thread": "BOARD", "decision": "super-inbox-refused", "source": "board",
                                 "message": textrules.short(f"refused sender {str(sender_id or '')[:48]!r}", 160)},
                                f"super-inbox-refused:{str(sender_id or '')[:48]}", quiet_s=3600.0)
        raise PermissionError(INBOX_REFUSAL)
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message must be a non-empty string")
    from .decision_models import SECRETS
    if SECRETS.search(message) or SECRETS.search(str(refs)):
        raise ValueError("Remove credentials from the report.")
    message = super_engine.mask_home(message)
    clean_kind = str(kind or "report").strip().lower()
    if not _KIND_RE.match(clean_kind):
        raise ValueError("kind must be a short lowercase slug")
    clean_sev = str(severity or "info").strip().lower()
    if clean_sev not in SEVERITIES:
        raise ValueError("severity must be info, warning or critical")
    if refs is not None and not isinstance(refs, dict):
        raise ValueError("refs must be an object")
    clean_refs: dict[str, str] = {}
    for k, v in list((refs or {}).items())[:12]:
        if isinstance(k, str) and isinstance(v, (str, int, float, bool)):
            clean_refs[textrules.short(super_engine.mask_home(k), 40)] = textrules.short(super_engine.mask_home(str(v)), 120)
    text = textrules.short(" ".join(message.split()), 500)
    stamp = now or store.now()
    entry = {"id": f"oi_{uuid.uuid4().hex[:10]}", "at": stamp, "sender": sender, "kind": clean_kind,
             "severity": clean_sev, "message": text, "refs": clean_refs}
    escalated = False
    with store.lock:
        box = _box_locked()
        inbox: list[dict[str, Any]] = box["orchInbox"]
        inbox.append(entry)
        if len(inbox) > MAX_ORCH_INBOX:
            del inbox[:-MAX_ORCH_INBOX]
        if clean_sev == "critical":
            fp = hashlib.sha256(f"inbox:{sender}:{clean_kind}:{clean_refs.get('thread_id', '')}:{text}".encode()).hexdigest()[:16]
            if not any(str(item.get("fingerprint") or "") == fp for item in box["feed"]):
                box["feed"].append({
                    "id": f"sf_{uuid.uuid4().hex[:10]}",
                    "at": stamp,
                    "kind": "escalation",
                    "tier": 2,
                    "mode": str(box["mode"]),
                    "title": textrules.short(f"{sender}: {clean_kind.replace('_', ' ')}", 80),
                    "message": textrules.short(text, 240),
                    "refs": {"sender": sender, "inbox_id": entry["id"], **clean_refs},
                    "fingerprint": fp,
                })
                if len(box["feed"]) > MAX_FEED_ITEMS:
                    del box["feed"][:-MAX_FEED_ITEMS]
                escalated = True
        else:
            box["noiseFilteredTotal"] = int(box.get("noiseFilteredTotal") or 0) + 1
        noise_total = int(box.get("noiseFilteredTotal") or 0)
    store.log_decision({"thread": clean_refs.get("thread_id") or "BOARD", "decision": "super-inbox",
                        "source": sender, "kind": "super" if escalated else clean_kind, "category": clean_kind,
                        "severity": clean_sev, "escalated": escalated})
    store.save_and_push()
    return {"accepted": True, "id": entry["id"], "sender": sender, "severity": clean_sev, "escalated": escalated,
            "noise_filtered": noise_total}


# ---- Spawning 1..N orchestrators, locally or in the cloud.

def spawn_orchestrators(
    count: int = 1,
    *,
    specs: list[dict[str, Any]] | None = None,
    cloud: bool = False,
    engine: str = "",
    model: str = "",
    summary: str = "",
    tags: list[str] | None = None,
    capability_profile: str = "",
    actor: str = "super",
) -> list[dict[str, Any]]:
    """Spawn 1..N scoped orchestrators in one call (ready pool ones when a spec names no threads). Each spec may set
    scope_thread_ids, summary, cloud, engine, model, tags, capability_profile, batch_id and orch_id; the keyword
    arguments are the defaults. Refused whole (OrchestratorCapError) when the batch would pass the active cap."""
    if specs is not None:
        if not isinstance(specs, list) or not specs or not all(isinstance(x, dict) for x in specs):
            raise ValueError("specs must be a non-empty list of objects")
        plan = specs
    else:
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count must be a positive integer")
        plan = [{} for _ in range(count)]
    cap = multi_orch.active_cap()
    if len(plan) > cap:
        raise ValueError(f"count must be at most {cap}")
    if multi_orch.active_scoped_count() + len(plan) > cap:
        raise multi_orch.OrchestratorCapError(f"at most {cap} active scoped orchestrators allowed")
    created: list[dict[str, Any]] = []
    for spec in plan:
        spec_cloud = spec.get("cloud", cloud)
        created.append(multi_orch.spawn_scoped(
            spec.get("scope_thread_ids") or [],
            summary=str(spec.get("summary") or summary or ""),
            batch_id=str(spec.get("batch_id") or ""),
            orch_id=str(spec.get("orch_id") or ""),
            actor=actor,
            cloud=spec_cloud,
            engine=spec.get("engine", engine),
            model=spec.get("model", model),
            tags=spec.get("tags", tags),
            capability_profile=spec.get("capability_profile", capability_profile),
            allow_empty_scope=True,
        ))
    store.log_decision({"thread": "BOARD", "decision": "super-spawned-orchestrators", "source": actor,
                        "count": len(created), "cloud": sum(1 for o in created if o.get("cloud")),
                        "ids": [str(o["orch_id"]) for o in created][:64]})
    return created


def orchestrators_summary() -> dict[str, Any]:
    items = multi_orch.list_orchestrators(include_retired=False)
    scoped = [o for o in items if o.get("role") == "batch"]
    return {
        "base": 1,
        "active_scoped": len(scoped),
        "cloud": sum(1 for o in scoped if o.get("cloud")),
        "local": sum(1 for o in scoped if not o.get("cloud")),
        "cap": multi_orch.active_cap(),
    }


# ---- The primary channel: the user's direct conversation with Super.
# Super follows its playbook (prompts/super-prompt.md, board/super_playbook.py): crisp replies with receipts, heavy
# work delegated to ORCH, UI edits gated behind three sketches, conflict-free waves, proactive cleanup. Messages are
# answered strictly in the order they arrived (a ticket queue), one reply per message, and a forked conversation is
# its own branch: nothing said in a fork reaches the main channel or another fork.

MAX_FORKS = 20
CHAT_VIEW_TURNS = 60      # the turns the page shows (GET /api/super/chat?limit=60): a reply returns the same window
# the intents that change the board; in a fork Super only names them. "delegate" (heavy work, or a UI change whose sketch
# is picked) hands the message to ORCH exactly like "route" does.
FORK_ACTS = frozenset({"route", "steer", "delegate", "spawn", "mode", "settle", "cleanup", "tick"})

_queue_cond = threading.Condition()
_queue_next = 0          # the next ticket handed out
_queue_serving = 0       # the ticket being answered


def _chat_turn(role: str, text: str, *, stamp: str = "", meta: dict[str, Any] | None = None) -> dict[str, Any]:
    turn: dict[str, Any] = {"id": f"sc_{uuid.uuid4().hex[:10]}", "at": stamp or store.now(), "role": role,
                            "text": textrules.short(text, 4000)}
    if meta:
        turn["meta"] = meta
    return turn


def _forks_locked(box: dict[str, Any]) -> dict[str, dict[str, Any]]:
    forks = box.get("forks")
    if not isinstance(forks, dict):
        forks = {}
        box["forks"] = forks
    return forks


def _turns_locked(box: dict[str, Any], fork: str) -> list[dict[str, Any]]:
    """The turn list of the main channel ("") or of one fork (KeyError for an unknown fork)."""
    if not fork:
        return box["chat"]
    rec = _forks_locked(box).get(fork)
    if not isinstance(rec, dict):
        raise KeyError(fork)
    if not isinstance(rec.get("chat"), list):
        rec["chat"] = []
    return rec["chat"]


def _fork_summary(rec: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(rec.get("id") or ""), "label": str(rec.get("label") or ""), "at": str(rec.get("at") or ""),
            "parent": str(rec.get("parent") or ""), "from_turn": str(rec.get("from_turn") or ""),
            "turns": len(rec.get("chat") or [])}


def set_full_screen(enabled: bool) -> None:
    with store.lock:
        _box_locked()["fullScreen"] = enabled
    store.save_and_push()


def get_chat(*, limit: int = 50, fork: str = "") -> dict[str, Any]:
    """The user's conversation with Super (or one fork of it): direct turns and the critical Tier 2 alerts only;
    orchestrator chatter is a count (noise_filtered), never a message."""
    bound = max(1, min(int(limit), MAX_CHAT_TURNS))
    fork = str(fork or "").strip()
    with store.lock:
        box = _box_locked()
        turns = _turns_locked(box, fork)
        messages = [copy.deepcopy(m) for m in turns if isinstance(m, dict) and m.get("role") in ("user", "super")]
        alerts = [copy.deepcopy(i) for i in reversed(box["feed"]) if isinstance(i, dict) and _is_critical_item(i)][:5]
        out: dict[str, Any] = {
            "mode": str(box["mode"]),
            "fullScreen": box.get("fullScreen", False) is True,
            "fork": fork,
            "messages": messages[-bound:],
            "critical_alerts": alerts,
            "noise_filtered": int(box.get("noiseFilteredTotal") or 0),
            "forks": [_fork_summary(r) for r in _forks_locked(box).values() if isinstance(r, dict)],
            "queue": {"waiting": max(0, _queue_next - _queue_serving - 1) if _queue_next else 0},
        }
    out["needs_you_triage"] = aggregate_state()["needs_you_triage"]
    out["orchestrators_summary"] = orchestrators_summary()
    return out


def fork_chat(*, from_turn: str = "", parent: str = "", label: str = "", actor: str = "user") -> dict[str, Any]:
    """Fork the main channel (or the fork `parent`) at `from_turn` (default: its last turn) into a new, isolated
    branch. KeyError for an unknown parent or turn, ValueError past MAX_FORKS."""
    t0 = time.perf_counter()
    parent = str(parent or "").strip()
    from_turn = str(from_turn or "").strip()
    with store.lock:
        box = _box_locked()
        forks = _forks_locked(box)
        if len(forks) >= MAX_FORKS:
            raise ValueError(f"at most {MAX_FORKS} forks: drop one first")
        source = _turns_locked(box, parent)
        if from_turn:
            idx = next((i for i, m in enumerate(source) if isinstance(m, dict) and m.get("id") == from_turn), None)
            if idx is None:
                raise KeyError(from_turn)
            copied = source[:idx + 1]
        else:
            copied = list(source)
        fid = f"fk_{uuid.uuid4().hex[:8]}"
        rec = {"id": fid, "label": textrules.short(str(label or "").strip() or f"fork {len(forks) + 1}", 60),
               "at": store.now(), "parent": parent, "from_turn": str(copied[-1].get("id") or "") if copied else "",
               "by": actor, "chat": copy.deepcopy(copied[-MAX_CHAT_TURNS:])}
        forks[fid] = rec
        summary = _fork_summary(rec)
    store.log_decision({"thread": "BOARD", "decision": "super-chat-fork", "source": actor, "fork": fid,
                        "parent": parent or "main", "turns": summary["turns"]})
    store.save_and_push()
    return {"ok": True, "fork": summary, "ms": round((time.perf_counter() - t0) * 1000, 2)}


def drop_fork(fork: str, *, actor: str = "user") -> bool:
    with store.lock:
        gone = _forks_locked(_box_locked()).pop(str(fork or ""), None) is not None
    if gone:
        store.log_decision({"thread": "BOARD", "decision": "super-chat-fork-dropped", "source": actor, "fork": fork})
        store.save_and_push()
    return gone


_SPAWN_RE = re.compile(r"\b(?:spawn|spin up|launch|start|add)\s+(?:(\d{1,3})\s+|(?:an?|one)\s+)?(cloud|local)?\s*orch(?:estrator)?s?\b",
                       re.I)
_MODE_VERB_RE = re.compile(r"\b(?:go|switch|mode|turn|set|back)\b", re.I)
_ROUTE_RE = re.compile(r"^\s*(?:task|orch|route|tell orch|ask orch)\s*[:,-]\s*(.+)$", re.I | re.S)
_STEER_RE = re.compile(r"^\s*(?:steer|actually|correction|also)\s*[:,-]\s*(.+)$", re.I | re.S)
_WAVE_RE = re.compile(r"^\s*waves?\s*[:,-]\s*(.+)$", re.I | re.S)
HELP_TEXT = ("I answer: status, round, task: <work> (to ORCH), steer: <note>, wave: T1 a.py; T2 b.py, cleanup, "
             "go active / go shadow, spawn N local|cloud orchestrators, rules.")


def _status_line() -> str:
    snap = aggregate_state()
    th, tri = snap["threads"], snap["needs_you_triage"]
    summ = orchestrators_summary()
    line = (f"{th['working']} working, {tri['real_escalations']} real escalation(s) in Needs You, {th['done']} done; "
            f"1 base + {summ['active_scoped']} scoped orchestrator(s) ({summ['cloud']} cloud).")
    if tri["routine_settleable"]:
        line += f" {tri['routine_settleable']} routine item(s) can be settled: say cleanup."
    return line


def _route(task: str, *, steer: bool = False) -> tuple[str, str]:
    from . import threads                          # late: threads imports modules that import this one
    from .decision_models import proposed_splits
    if not steer and proposed_splits(task):
        return "Send one goal per task, or use wave: to plan the list first.", "split"
    task = textrules.short(task.strip(), 4000)
    rt = federation.active_runtime()
    if not steer and rt and rt.cfg.runs_master and get_mode() == "active":
        try:
            placed = federation.queue_remote("thread.dispatch", "super-" + uuid.uuid4().hex, "auto", "",
                                             {"text": task, "title": threads.title_from(task)[:200]}, local_only=True)
            return f"Queued {placed['thread']} on {placed['board']}.", "route"
        except federation.PlacementError:
            pass  # No eligible peer. Keep work on the local orchestrator.
    text = (f"Steer from the user, via Super (a correction to the task you are on): {task}" if steer
            else f"From the user, via Super: {task}")
    intent = "steer" if steer else "route"
    msg = threads.enqueue(multi_orch.BASE_THREAD, text, principal="user", by="you", via="super", entryChannel="super")
    if msg is None:
        return "ORCH didn't take it just now (it is held or busy); say it again in a moment.", f"{intent}-refused"
    if steer:
        return "Steer passed to ORCH for the task it is on. " + super_playbook.receipt("steer", ["ORCH"]), intent
    return ("Handed to ORCH; it makes the thread(s). I'll only come back if it needs your decision. "
            + super_playbook.receipt("delegated", ["ORCH"])), intent


def _respond(text: str, actor: str, *, fork: str = "") -> tuple[str, str]:
    """Super's reply to one chat message and what it did (intent). In a fork Super only plans: an action that would
    change the board is named, not done, so the branch stays isolated."""
    reply, intent = _respond_raw(text, actor, fork=fork)
    return super_playbook.crisp(reply), intent


def _respond_raw(text: str, actor: str, *, fork: str) -> tuple[str, str]:
    low = text.lower().strip()
    delegation = re.fullmatch(r"(delegate|reserve) (tests|builds|starts) in ([a-z0-9_.-]+/[a-z0-9_.-]+)", low)
    if delegation:
        if fork or actor != "user":
            return "Only the owner in the main chat can change delegations.", "fork-plan"
        verb, kind, repo = delegation.groups()
        with store.lock:
            _box_locked().setdefault("delegations", {}).setdefault(repo, {})[kind] = verb == "delegate"
        return f"Recorded: {verb} {kind} in {repo}.", "delegation"
    intent = _intent_of(text, low)
    if intent == "other" and actor == "user":
        with store.lock:
            box = _box_locked()
            history = copy.deepcopy(_turns_locked(box, fork)[-7:-1])
            memory = copy.deepcopy(box.get("delegations", {}))
        tool, answer = super_engine.ENGINE.think(super_engine.compact(aggregate_state()), message=text, history=history, memory=memory)
        if not tool:
            return "Super could not get a model reply. " + _status_line(), "status"
        if tool == "answer":
            return answer, "answer"
        if tool == "ask":
            store.log_decision({"thread": "BOARD", "decision": "super-escalation", "kind": "super",
                                "source": "super"})
            return answer, "ask"
        if tool in ("delegate", "steer"):
            intent = tool
    if fork and intent in FORK_ACTS:
        return (f"In this fork I only plan ({intent}): say it in the main channel to act on it."), "fork-plan"
    if intent == "route":
        m = _ROUTE_RE.match(text)
        return _route(m.group(1) if m else text)
    if intent == "steer":
        m = _STEER_RE.match(text)
        return _route(m.group(1) if m else text, steer=True)
    if intent == "wave":
        m = _WAVE_RE.match(text)
        try:
            tasks = super_playbook.parse_wave_spec(m.group(1) if m else "")
            waves = super_playbook.plan_waves(tasks)
        except ValueError as exc:
            return f"Couldn't plan the waves: {exc}.", "wave-refused"
        if not tasks:
            return "Give me tasks and files: wave: T1 a.py b.py; T2 c.py.", "wave-refused"
        return (f"{len(waves)} wave(s), zero file conflicts: {super_playbook.format_waves(waves)}. "
                "Say task: dispatch wave 1 to send it."), "wave"
    if intent == "sketch-gate":
        return ("UI change: sketch first. I'll ask ORCH for three options (SVG/HTML) and you pick one before any "
                "production edit. Say \"go with option 1, 2 or 3\" once you've seen them."), "sketch-gate"
    if intent == "delegate":
        return _route(text)
    if intent == "spawn":
        m = _SPAWN_RE.search(low)
        n = int((m.group(1) if m else "") or 1)
        cloud = ((m.group(2) if m else "") or "").lower() == "cloud"
        try:
            made = spawn_orchestrators(n, cloud=cloud, actor=actor, summary="spawned from Super chat")
        except (ValueError, multi_orch.OrchestratorCapError) as exc:
            return f"Couldn't spawn: {exc}.", "spawn-refused"
        where = "cloud" if cloud else "local"
        ids = [str(o["orch_id"]) for o in made]
        return (f"Spawned {len(made)} {where} orchestrator(s): {', '.join(ids[:5])}" + ("…" if len(made) > 5 else ".")
                + " " + super_playbook.receipt("spawned", ids[:3])), "spawn"
    if intent == "mode":
        if re.search(r"\bactive\b", low):
            res = set_mode("active", actor=actor)
            return ("Active mode: I settle routine items myself and bring you only critical ones." if res["changed"]
                    else "Already active."), "mode"
        res = set_mode("shadow", actor=actor)
        return ("Shadow mode: I only log what I would do." if res["changed"] else "Already in shadow mode."), "mode"
    if intent == "cleanup":
        done = settle_routine_needs_you(actor=actor)
        retired = multi_orch.watch()
        if not done and not retired:
            return "Nothing to clean up: Needs You holds only real escalations and no finished orchestrator is left.", \
                "cleanup"
        return (f"Cleaned up: settled {len(done)} routine item(s), retired {len(retired)} finished orchestrator(s). "
                + super_playbook.receipt("cleanup", [*done[:4], *retired[:2]])), "cleanup"
    if intent == "settle":
        done = settle_routine_needs_you(actor=actor)
        return ((f"Settled {len(done)} routine item(s): {', '.join(done[:8])}. " + super_playbook.receipt("settled", done[:4]))
                if done else "Nothing routine to settle: Needs You holds only real escalations."), "settle"
    if intent == "tick":
        res = tick(force_digest=True)
        return f"Checked the board ({res['mode']}): {len(res['executed'])} routine action(s) done. " + _status_line(), "tick"
    if intent == "rules":
        names = super_playbook.rule_names()
        return ("My playbook: " + ", ".join(names) + "." if names else "My playbook file is missing."), "rules"
    if intent == "help":
        return HELP_TEXT, "help"
    if intent == "round":
        return "Round: " + _status_line(), "round"
    if intent == "status":
        return _status_line(), "status"
    return _status_line() + " " + HELP_TEXT, "status"


def _intent_of(text: str, low: str) -> str:
    if _ROUTE_RE.match(text):
        return "route"
    if _STEER_RE.match(text):
        return "steer"
    if _WAVE_RE.match(text):
        return "wave"
    if _SPAWN_RE.search(low):
        return "spawn"
    if super_playbook.is_ui_change(text):
        return "delegate" if super_playbook.sketch_chosen(text) else "sketch-gate"
    if super_playbook.is_heavy(text):
        return "delegate"
    if _MODE_VERB_RE.search(low) and re.search(r"\b(?:active|shadow)\b", low):
        return "mode"
    if re.search(r"\bclean\s*-?\s*up\b|\btidy\b", low):
        return "cleanup"
    if "settle" in low:
        return "settle"
    if low in ("tick", "run tick", "check") or low.startswith("tick"):
        return "tick"
    if low in ("rules", "playbook", "your rules", "show rules"):
        return "rules"
    if low in ("help", "?", "commands"):
        return "help"
    if re.match(r"^(?:round|control round)\b", low):
        return "round"
    if re.match(r"^(?:status|summary|report|how are we|what's up|whats up)\b", low):
        return "status"
    return "other"


def _take_ticket() -> int:
    global _queue_next
    with _queue_cond:
        ticket = _queue_next
        _queue_next += 1
        return ticket


def _wait_turn(ticket: int, timeout: float = 120.0) -> None:
    with _queue_cond:
        _queue_cond.wait_for(lambda: _queue_serving == ticket, timeout=timeout)


def _done_turn(ticket: int) -> None:
    global _queue_serving
    with _queue_cond:
        _queue_serving = max(_queue_serving, ticket + 1)
        _queue_cond.notify_all()


def post_chat(text: str, *, actor: str = "user", fork: str = "") -> dict[str, Any]:
    """The user writes to Super: the message and Super's crisp reply are kept (board.db), the intent is acted on.
    Messages are answered in arrival order: one sent while Super is still answering waits its turn (queued_ms), and
    each reply names the message it answers (reply_to). KeyError for an unknown fork."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")
    from .decision_models import SECRETS
    if SECRETS.search(text):
        raise ValueError("Remove credentials before sending.")
    clean = text.strip()
    if len(clean) > 4000:
        raise ValueError("text is at most 4000 characters")
    clean = super_engine.mask_home(clean)
    fork = str(fork or "").strip()
    with store.lock:
        _turns_locked(_box_locked(), fork)         # an unknown fork is refused before it takes a ticket
    ticket = _take_ticket()
    t_in = time.perf_counter()
    try:
        _wait_turn(ticket)
        t_start = time.perf_counter()
        with store.lock:
            turns = _turns_locked(_box_locked(), fork)
            user_turn = _chat_turn("user", clean, meta={"by": actor, "seq": ticket})
            turns.append(user_turn)
            if len(turns) > MAX_CHAT_TURNS:
                del turns[:-MAX_CHAT_TURNS]
        reply, intent = _respond(clean, actor, fork=fork)
        meta = {"intent": intent, "reply_to": user_turn["id"], "seq": ticket,
                "queued_ms": round((t_start - t_in) * 1000, 2), "ms": round((time.perf_counter() - t_start) * 1000, 2)}
        with store.lock:
            turns = _turns_locked(_box_locked(), fork)
            turns.append(_chat_turn("super", reply, meta=meta))
            if len(turns) > MAX_CHAT_TURNS:
                del turns[:-MAX_CHAT_TURNS]
    finally:
        _done_turn(ticket)
    store.log_decision({"thread": "BOARD", "decision": "super-chat", "source": actor, "intent": intent,
                        **({"fork": fork} if fork else {})})
    store.save_and_push()
    return {"ok": True, "reply": reply, "intent": intent, "reply_to": user_turn["id"], "seq": ticket,
            "queued_ms": meta["queued_ms"], "ms": meta["ms"], "chat": get_chat(limit=CHAT_VIEW_TURNS, fork=fork)}
