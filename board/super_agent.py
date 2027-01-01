"""Native `Super` Executive Supervisor Agent v1 (super-agent-architecture.md).

`Super` sits above 1..N orchestrators (base + scoped batch orchestrators),
aggregates compact structured telemetry across orchestrators, threads, open
Result Cards, quota windows, and fleet health (strict upward isolation: zero
raw agent transcripts), filters out high-frequency ORCH chatter, and emits few
calm human-readable executive digest and Tier 2 escalation items.

Modes:
- `"shadow"` (default Day 1): evaluates every candidate Tier 0/1/2 decision and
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
import threading
import time
import uuid
from typing import Any, Literal

from . import config, federation, fleet, multi_orch, quota, result_cards, store, textrules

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

_last_periodic_mono = 0.0


def _box_locked() -> dict[str, Any]:
    box = store.state.setdefault("superAgent", {})
    if not isinstance(box, dict):
        box = {}
        store.state["superAgent"] = box
    if box.get("mode") not in MODES:
        box["mode"] = "shadow"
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


def _safe_open_cards() -> list[dict[str, Any]]:
    """Open cards for the rollup: what needs a human (escalation, failure, paused) comes before turn results,
    so a flood of the latter never pushes an escalation past the limit."""
    try:
        cards = result_cards.list_cards(status="open", limit=500)
    except Exception:
        return []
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
                    if isinstance(e, dict) and str(e.get("decision") or "") in ("rest", "handoff", "waits"))
        for oid, rec in (store.state.get("orchestrators") or {}).items():
            if oid != multi_orch.BASE_ID and isinstance(rec, dict):
                keys.update(_ev_key("ev", e) for e in rec.get("pending_events") or [] if isinstance(e, dict))
    try:
        recent = store.recent_decisions("ORCH", 50)
        keys.update(_ev_key("dec", d) for d in recent if isinstance(d, dict) and str(d.get("decision") or "") in ORCH_NOISE_DECISIONS)
    except Exception as exc:
        logging.getLogger(__name__).debug("could not inspect recent ORCH decisions: %s", type(exc).__name__)
    return keys


def _count_orch_noise() -> int:
    return len(_orch_noise_keys())


def aggregate_state() -> dict[str, Any]:
    """Build a compact executive rollup across orchestrators, threads, open cards, quota, and fleet.
    Strict upward isolation: reads only structured metadata/rollups, never raw thread transcripts."""
    orchs = multi_orch.list_orchestrators(include_retired=True)
    retire_ready = multi_orch.candidates_to_retire()
    open_cards = _safe_open_cards()
    quota_rollup = _safe_quota_rollup()
    fleet_rollup = _safe_fleet_rollup()
    noise_filtered = _count_orch_noise()

    with store.lock:
        threads_map = store.state.get("threads") or {}
        perms = store.state.get("permissions") or []
        counts = {"total": 0, "working": 0, "need": 0, "done": 0, "complete": 0, "held": 0}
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
                "rule": textrules.short(str(p.get("rule") or ""), 120),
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
        "threads": counts,
        "cards": {
            "open_total": len(open_cards),
            "escalations": len(escalation_cards),
            "closable_done": len(stale_closed_cards),
            "escalation_items": [
                {
                    "card_id": str(c["card_id"]),
                    "thread_id": str(c["thread_id"]),
                    "kind": str(c["kind"]),
                    "title": textrules.short(str(c.get("title") or ""), 100),
                }
                for c in escalation_cards[:12]
            ],
            "closable_ids": [str(c["card_id"]) for c in stale_closed_cards],
        },
        "permissions": {
            "waiting_count": len(waiting_perms),
            "waiting": waiting_perms[:12],
        },
        "quota": quota_rollup,
        "fleet": fleet_rollup,
        "noise_filtered": noise_filtered,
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
            "reason": f"{card['thread_id']} ({card['kind']}): {card['title']}",
            "refs": {"card_id": card["card_id"], "thread_id": card["thread_id"], "kind": card["kind"]},
        })

    return decisions


def _digest_fingerprint(mode: str, snapshot: dict[str, Any], executed_count: int) -> str:
    basis = {
        "mode": mode,
        "threads": snapshot["threads"],
        "orchs": snapshot["orchestrators"],
        "open_cards": snapshot["cards"]["open_total"],
        "escalations": snapshot["cards"]["escalations"],
        "waiting_perms": snapshot["permissions"]["waiting_count"],
        "quota_worst": snapshot["quota"]["worst_level"],
        "fleet_unhealthy": snapshot["fleet"]["unhealthy"],
        "executed": executed_count,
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
    return True


def _tick(*, now: str | None = None, force_digest: bool = False) -> dict[str, Any]:
    stamp = now or store.now()
    mode = get_mode()
    snapshot = aggregate_state()
    candidates = evaluate_candidates(snapshot)

    executed: list[dict[str, Any]] = []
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
        if executed:
            # Refresh rollup after active Tier 0 actions so the calm digest reflects post-action state.
            snapshot = aggregate_state()

    tier2 = [c for c in candidates if c["tier"] == 2]
    digest_fp = _digest_fingerprint(mode, snapshot, len(executed))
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
        existing_fps = {str(item.get("fingerprint") or "") for item in feed_list[-25:]}

        # Surface Tier 2 escalations calmly (deduplicated so repeated ticks stay quiet).
        for esc in tier2:
            efp = hashlib.sha256(f"esc:{esc['action']}:{esc['target']}:{esc['reason']}".encode()).hexdigest()[:16]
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

        # Emit one calm digest when state materially changed (or explicitly forced).
        if force_digest or box.get("lastDigestFingerprint") != digest_fp:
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
            "title": textrules.short(str(title or thread_id), 80),
            "message": textrules.short(str(summary or ""), 240),
            "refs": {"thread_id": str(thread_id), "reason": str(reason or "")},
            "fingerprint": fp,
        })
        if len(box["feed"]) > MAX_FEED_ITEMS:
            del box["feed"][:-MAX_FEED_ITEMS]
        box["escalationFingerprints"] = [*known, fp][-MAX_ESCALATION_FINGERPRINTS:]
    store.log_decision({
        "thread": str(thread_id),
        "decision": "super-escalation",
        "source": "super",
        "reason": textrules.short(str(summary or ""), 240),
        "kind": str(reason or ""),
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
    return tick()


def get_feed(
    *,
    limit: int = 20,
    tier: int | None = None,
    include_counterfactuals: bool = False,
) -> dict[str, Any]:
    """Read the calm human-readable Super feed and rollup metrics."""
    bound = max(1, min(int(limit), MAX_FEED_ITEMS))
    with store.lock:
        box = _box_locked()
        raw_feed = list(reversed(box["feed"]))
        if tier is not None:
            raw_feed = [item for item in raw_feed if int(item.get("tier", 0)) == tier]
        feed_out = copy.deepcopy(raw_feed[:bound])
        out: dict[str, Any] = {
            "mode": str(box["mode"]),
            "last_tick_at": str(box.get("lastTickAt") or ""),
            "tick_count": int(box.get("tickCount") or 0),
            "noise_filtered": int(box.get("noiseFilteredTotal") or 0),
            "feed": feed_out,
        }
        if include_counterfactuals:
            out["counterfactuals"] = copy.deepcopy(list(reversed(box["counterfactuals"]))[:bound])
    out["summary"] = aggregate_state()
    return out
