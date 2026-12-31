"""Periodic zombie & handoff reconciler.

Threads whose work is finished, or whose hand-over nobody picked up, used to stay in "waiting", "paused" or "needs
you" forever: the decision path only marks a merged thread complete, the stalled-thread watchdog skips every thread
with a handoff, hold, wait or complete mark, and the round reconciler only looks at handoffs it once recorded. This
module sweeps them from time to time (watchdog.check_zombie_reconciler), in five bounded phases:

  1. refresh the GitHub state of idle threads' open/unknown pull requests (a few per sweep, outside the lock);
  2. close idle threads whose pull request is verifiably merged (an owner/production hold is escalated instead);
  3. close idle threads that are verifiably complete with no open pull request and no open question, when the owner's
     guarded auto-accept (auto_accept_complete) is on; otherwise only clear their stale hand-over so they show in the
     owner's accept row;
  4. continue orphaned stale handoffs (at most max_auto_continues times), then escalate them as blockers;
  5. close paused threads whose closed pull request was superseded; escalate the other closed ones.

Safety: store.lock is never held across gh/git/subprocess I/O. ORCH, review/probe threads, threads that run, start,
have a message queued or running, an open permission card, a decision being made or a review going are never touched.
Every change is re-validated under the lock against the snapshot it was planned from (the thread's `updated`).
A dry run plans the same actions and changes nothing (no probes either). Genuine blockers go to Super's executive feed
as deduplicated Tier 2 escalations (super_agent.record_escalation).
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from . import config, ghcalls, holds, store, textrules

ACTOR = "reconciler"
CALLER = "reconciler"
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "interval_s": 300,
    "complete_grace_s": 600,
    "handoff_stale_s": 900,
    "closed_pr_grace_s": 1800,
    "pr_probe_budget": 6,
    "max_auto_continues": 2,
    "batch_limit": 32,
}
PR_RECHECK_S = 900.0          # a pull request's state is asked again at most this often per thread
PR_IDLE_S = 900.0             # only threads idle this long get their pull request probed
PR_CHECKED = "reconcilerPrCheckedAt"
CONTINUES = "reconcilerContinues"
BUSY_MSG_STATES = frozenset({"queued", "running", "steering", "steered", "pending", "intake"})
OPEN_CARD_STATES = frozenset({"waiting", "deciding"})
MOVED_TRUNK = frozenset({"queued", "running", "testing", "merging"})
RETRY_LIMIT = 3

CLOCK: Callable[[], float] = time.time
_sweep_lock = threading.Lock()
_last_sweep = time.time()     # the first unforced sweep waits one interval after start: restart recovery goes first


def settings(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """The `zombie_reconciler` block of board-settings.json over DEFAULTS (bad values fall back to the default)."""
    block = raw if raw is not None else config.setting("zombie_reconciler", {})
    cfg = dict(DEFAULTS)
    if not isinstance(block, dict):
        return cfg
    if "enabled" in block:
        cfg["enabled"] = bool(block["enabled"])
    for key, default in DEFAULTS.items():
        if key == "enabled" or key not in block:
            continue
        try:
            val = type(default)(block[key])
        except (TypeError, ValueError):
            continue
        if val >= 0:
            cfg[key] = val
    return cfg


# ---- reading a thread (under the lock, no mutation) -------------------------------------------------------------------


def _pr(t: dict[str, Any]) -> dict[str, Any]:
    pr = t.get("pr")
    return pr if isinstance(pr, dict) and (pr.get("ref") or pr.get("number")) else {}


def _pr_state(t: dict[str, Any]) -> str:
    return str(_pr(t).get("state") or "").strip().upper()


def _ref(t: dict[str, Any]) -> str:
    pr = _pr(t)
    return str(pr.get("ref") or (f"{pr.get('repo')}#{pr.get('number')}" if pr.get("repo") else "")).lower()


def merged(t: dict[str, Any]) -> bool:
    """The thread's pull request is verifiably merged (a verified MERGED binding, or the merge queue merged it)."""
    pr = _pr(t)
    if pr and str(pr.get("state") or "").upper() == "MERGED" and pr.get("verified") is True:
        return True
    tq = t.get("trunkQueue")
    return isinstance(tq, dict) and str(tq.get("state") or "").lower() == "merged"


def superseded(t: dict[str, Any]) -> str:
    """What replaced the thread's closed pull request ('' when nothing recorded does)."""
    for key in ("supersededBy", "replacedBy"):
        if t.get(key):
            return str(t[key])
    own = _ref(t)
    for ref, rec in (t.get("lifecyclePrs") or {}).items():
        if str(ref).lower() != own and isinstance(rec, dict) and rec.get("state") == "MERGED":
            return str(ref)
    return ""


def _open_question(t: dict[str, Any]) -> bool:
    return not textrules.is_none(t.get("needs"))


def _busy_threads() -> set[str]:
    busy = {str(m.get("thread")) for m in store.state["messages"]
            if isinstance(m, dict) and m.get("state") in BUSY_MSG_STATES}
    busy.update(str(p.get("thread")) for p in store.state.get("permissions") or []
                if isinstance(p, dict) and p.get("state") in OPEN_CARD_STATES)
    return busy


def untouchable(tid: str, t: Any, busy: set[str]) -> str:
    """Why the reconciler must leave this thread alone ('' when it may look at it). Under the lock."""
    from . import runs, status
    if tid == "ORCH" or not isinstance(t, dict):
        return "orchestrator"
    if t.get("status") == "done":
        return "done"
    if t.get("kind") in ("review", "probe"):
        return "review or probe"
    if t.get("run") == "running" or tid in store.procs or tid in runs._starting:
        return "running"
    if tid in busy:
        return "message queued/running or permission card open"
    if t.get("deciding") or t.get("needs") == status.DECIDING_NOTE:
        return "deciding"
    if t.get("waitingReview") and status.review_going(t):
        return "review going"
    return ""


def _idle_s(t: dict[str, Any], now: float) -> float:
    updated = store.ts(t.get("updated"))
    return now - updated if updated else float("inf")


def _blocked_reason(tid: str, t: dict[str, Any]) -> str:
    """Why a stale handoff cannot simply be continued ('' when it can)."""
    from . import status
    if (t.get("retry") or {}).get("exhausted"):
        return "automatic retries exhausted"
    if t.get("chainExhausted"):
        return "every engine of the order failed"
    raw_parked = t.get("parked")
    parked: dict[str, Any] = raw_parked if isinstance(raw_parked, dict) else {}
    try:
        if int(parked.get("retries") or 0) >= RETRY_LIMIT:
            return f"unrecoverable after {parked.get('retries')} retries"
    except (TypeError, ValueError):
        pass
    if t.get("conflict") or t.get("mergeConflict"):
        return "unresolved merge conflict"
    if status.asks_user(tid, t):
        return "waits for a user decision"
    return ""


# ---- planning ---------------------------------------------------------------------------------------------------------


def accept_delay_s() -> int | None:
    """The owner's guarded auto-accept delay for complete threads (None: the owner accepts them by hand)."""
    from . import decisions
    return decisions.auto_accept_delay_seconds()


def _act(tid: str, t: dict[str, Any], action: str, phase: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {"thread": tid, "action": action, "phase": phase, "reason": reason,
            "updated": str(t.get("updated") or ""), "title": textrules.short(str(t.get("title") or tid), 100), **extra}


def plan_thread(tid: str, t: dict[str, Any], now: float, cfg: dict[str, Any], busy: set[str]) -> dict[str, Any] | None:
    """The one action this sweep would take on the thread (None when nothing). Under the lock, reads only."""
    if untouchable(tid, t, busy):
        return None
    idle = _idle_s(t, now)
    hard = holds.hard_reason(t)
    state = _pr_state(t)
    ref = _ref(t)

    # Phase 2: verified merged pull request.
    if merged(t):
        if idle < cfg["complete_grace_s"]:
            return None
        if hard:
            return _act(tid, t, "escalate", "merged-held",
                        f"PR {ref or '(merge queue)'} already merged while the thread is held ({hard})",
                        fingerprint=f"merged-held:{tid}:{ref}")
        return _act(tid, t, "close", "merged-pr", f"PR {ref or '(merge queue)'} verifiably merged")

    # Phase 5: verified closed (not merged) pull request.
    if state == "CLOSED" and _pr(t).get("verified") is True:
        if idle < cfg["closed_pr_grace_s"]:
            return None
        by = superseded(t)
        if by and not hard:
            return _act(tid, t, "close", "superseded-pr", f"closed PR {ref} superseded by {by}")
        return _act(tid, t, "escalate", "closed-pr",
                    f"PR {ref} was closed without merging" + (f" while held ({hard})" if hard else "")
                    + "; decide whether to reopen, replace or close the thread",
                    fingerprint=f"closed-pr:{tid}:{ref}")

    open_pr = bool(_pr(t)) and state not in ("MERGED",)

    # Phase 3: verified complete thread without an open pull request.
    raw_ld = t.get("lastDecision")
    ld: dict[str, Any] = raw_ld if isinstance(raw_ld, dict) else {}
    complete = t.get("complete") is True or (ld.get("kind") == "complete" and not _open_question(t))
    if complete and not open_pr:
        if (idle < cfg["complete_grace_s"] or hard or _open_question(t) or t.get("waitFor") or t.get("startWhen")
                or (isinstance(t.get("trunkQueue"), dict) and t["trunkQueue"].get("state") in MOVED_TRUNK)):
            return None
        delay = accept_delay_s()
        if delay is not None and idle >= delay:
            return _act(tid, t, "close", "complete", "verified complete, nothing open")
        # The owner accepts complete threads themselves (auto_accept_complete off): only take it out of the waiting
        # limbo, so it shows in the owner's accept row instead of rotting in "waiting".
        if t.get("handoff") or t.get("parked"):
            return _act(tid, t, "surface", "complete", "verified complete; stale hand-over cleared for acceptance")
        return None

    # Phase 4: orphaned/stale handoff.
    if t.get("handoff") and not t.get("complete"):
        if idle < cfg["handoff_stale_s"] or holds.hold_of(t) or store.ts(t.get("snoozeUntil")) > now:
            return None
        if any(t.get(k) for k in ("waitFor", "startWhen", "waitingProbe", "waitingWinVerify")):
            return None
        if isinstance(t.get("trunkQueue"), dict) and t["trunkQueue"].get("state") in MOVED_TRUNK:
            return None
        raw_lim = t.get("limit")
        lim: dict[str, Any] = raw_lim if isinstance(raw_lim, dict) else {}
        if store.ts(lim.get("until")) > now:
            return None
        item = textrules.short(str((t.get("handoff") or {}).get("item") or "the hand-over"), 160) \
            if isinstance(t.get("handoff"), dict) else "the hand-over"
        n = int(t.get(CONTINUES) or 0)
        blocked = _blocked_reason(tid, t)
        if blocked or n >= cfg["max_auto_continues"]:
            why = blocked or f"still stuck after {n} automatic continuation(s)"
            return _act(tid, t, "escalate-handoff", "handoff", f"stale handoff ({item}): {why}",
                        item=item, fingerprint=f"handoff:{tid}:{n}:{why}")
        return _act(tid, t, "continue", "handoff", f"orphaned handoff idle {int(idle // 60)} min ({item})",
                    item=item, n=n + 1)
    return None


def _probe_candidates(now: float, cfg: dict[str, Any], busy: set[str]) -> list[tuple[str, str, int, str]]:
    out: list[tuple[str, str, int, str]] = []
    for tid, t in store.state["threads"].items():
        if len(out) >= cfg["pr_probe_budget"]:
            break
        if untouchable(tid, t, busy) or merged(t):
            continue
        pr = _pr(t)
        if not pr or _pr_state(t) not in ("", "OPEN", "UNKNOWN"):
            continue
        repo, num = str(pr.get("repo") or ""), pr.get("number") or pr.get("pr")
        if not repo and "#" in str(pr.get("ref") or ""):
            repo, _, num = str(pr["ref"]).partition("#")
        try:
            number = int(num or 0)
        except (TypeError, ValueError):
            continue
        if not repo or number <= 0 or _idle_s(t, now) < PR_IDLE_S:
            continue
        try:
            checked = float(t.get(PR_CHECKED) or 0)
        except (TypeError, ValueError):
            checked = 0.0
        if now - checked < PR_RECHECK_S:
            continue
        out.append((tid, repo, number, str(t.get("updated") or "")))
    return out


# ---- applying ---------------------------------------------------------------------------------------------------------


def _probe(cands: list[tuple[str, str, int, str]], now: float) -> list[dict[str, Any]]:
    """Ask GitHub for each pull request (outside the lock), then bind what came back (under it)."""
    from . import status
    answers = []
    for tid, repo, number, updated in cands:
        data = ghcalls.json_call(CALLER, ["pr", "view", str(number), "-R", repo, "--json",
                                          "state,mergedAt,closedAt,headRefOid,url"], timeout=20)
        answers.append((tid, repo, number, updated, data if isinstance(data, dict) else None))
    out: list[dict[str, Any]] = []
    with store.lock:
        for tid, repo, number, updated, data in answers:
            t = store.state["threads"].get(tid)
            if not isinstance(t, dict) or str(t.get("updated") or "") != updated:
                continue
            t[PR_CHECKED] = now
            state = str((data or {}).get("state") or "").upper()
            if state not in ("OPEN", "MERGED", "CLOSED"):
                out.append({"thread": tid, "ref": f"{repo}#{number}", "state": "unknown"})
                continue
            status.bind_pr(t, repo, number, state=state, head=str(data.get("headRefOid") or ""),  # type: ignore[union-attr]
                           merged_at=str(data.get("mergedAt") or ""), url=str(data.get("url") or ""),  # type: ignore[union-attr]
                           verified=True, pr_times={"closedAt": data.get("closedAt"),  # type: ignore[union-attr]
                                                    "mergedAt": data.get("mergedAt")})  # type: ignore[union-attr]
            out.append({"thread": tid, "ref": f"{repo}#{number}", "state": state})
    return out


def _still(act: dict[str, Any]) -> dict[str, Any] | None:
    """The thread, when it is still exactly as planned. Under the lock."""
    t = store.state["threads"].get(act["thread"])
    if not isinstance(t, dict) or str(t.get("updated") or "") != act["updated"]:
        return None
    if untouchable(act["thread"], t, _busy_threads()):
        return None
    return t


def _close(act: dict[str, Any]) -> bool:
    from . import cycle, grants, rounds
    tid = act["thread"]
    with store.lock:
        t = _still(act)
        if t is None:
            return False
        cycle.close(tid, t, f"zombie-reconciler-{act['phase']}", False, actor=ACTOR)
        store.invalidate_decision(t)
        now = store.now()
        for k in ("handoff", "parked", "hold", "waitFor", "startWhen", "snoozeUntil", "deciding", "cutOff"):
            t.pop(k, None)
        t.update(status="done", complete=True, needs="", options=[], updated=now)
        t["acceptedBy"] = {"by": ACTOR, "at": now, "reason": act["reason"]}
        t["lastDecision"] = {"kind": "done", "source": ACTOR, "at": now, "reason": act["reason"]}
        grants.closed(t)
        rounds.box()["seen"].pop(tid, None)
    _settle_cards(tid)
    store.log_decision({"thread": tid, "decision": "zombie-reconciled-done", "source": ACTOR,
                        "phase": act["phase"], "reason": act["reason"]})
    return True


def _settle_cards(tid: str) -> int:
    from . import result_cards
    settled = 0
    try:
        cards = result_cards.list_cards(thread_id=tid, status="open", limit=50)
    except Exception:
        return 0
    for card in cards:
        if card.get("kind") != "turn_result":
            continue
        try:
            result_cards.settle_card(str(card["card_id"]), action_id="auto_close", actor=ACTOR,
                                     note="thread closed by the zombie reconciler")
            settled += 1
        except (KeyError, ValueError, result_cards.CardAlreadySettledError):
            continue
    return settled


def _surface(act: dict[str, Any]) -> bool:
    from . import rounds
    tid = act["thread"]
    with store.lock:
        t = _still(act)
        if t is None:
            return False
        t.pop("handoff", None)
        t.pop("parked", None)
        rounds.box()["seen"].pop(tid, None)
        t["status"] = "need"
        t["updated"] = store.now()
    store.log_decision({"thread": tid, "decision": "zombie-complete-surfaced", "source": ACTOR,
                        "reason": act["reason"]})
    return True


def _escalate(act: dict[str, Any]) -> bool:
    """Surface the blocker to Super's feed. Returns whether it was new (deduplicated by fingerprint)."""
    from . import super_agent
    fresh = super_agent.record_escalation(act["thread"], act["title"], act["reason"], act["phase"], act["fingerprint"])
    if fresh:
        store.log_decision({"thread": act["thread"], "decision": "zombie-blocker-escalated", "source": ACTOR,
                            "phase": act["phase"], "reason": act["reason"]})
    return fresh


def _escalate_handoff(act: dict[str, Any]) -> bool:
    from . import rounds, status
    tid = act["thread"]
    with store.lock:
        t = _still(act)
        if t is None:
            return False
        t.pop("handoff", None)
        t.pop("parked", None)
        rounds.box()["seen"].pop(tid, None)
        now = store.now()
        t["status"], t["complete"] = "need", False
        t["needs"] = (f"The board's reconciler found this thread stuck in a hand-over: {act['reason']}. "
                      "Please decide how to continue.")
        t["options"] = status.recovery_options(act.get("item") or "", t.get("options"), rec=True)
        t["lastDecision"] = {"kind": "ask-user", "source": ACTOR, "at": now, "reason": t["needs"]}
        t["updated"] = now
    _escalate(act)
    return True


def continuation_text(act: dict[str, Any]) -> str:
    return (f"Board reconciler: this thread sat in a hand-over ({act.get('item') or 'the hand-over'}) with nothing "
            "running. Continue where you stopped: finish what is left, verify it, and report. If something blocks "
            "you, say exactly what it is and which decision you need.")


def _continue(act: dict[str, Any]) -> bool:
    from . import orders, rounds, threads
    tid = act["thread"]
    with store.lock:
        t = _still(act)
        if t is None:
            return False
        before: dict[str, Any] = {k: t[k] for k in ("handoff", "parked", "status") if k in t}
        t.pop("handoff", None)
        t.pop("parked", None)
        rounds.box()["seen"].pop(tid, None)
        t[CONTINUES] = int(act["n"])
        t["needs"] = ""
        t["updated"] = store.now()
    msg = threads.enqueue(tid, continuation_text(act), by_orch=True, orch_kind="continue", decider=orders.ENGINE,
                          reconciler=True)
    if msg is None:
        with store.lock:
            t = store.state["threads"].get(tid)
            if isinstance(t, dict) and not t.get("handoff"):
                t.update(before)
        return False
    store.log_decision({"thread": tid, "decision": "zombie-handoff-continued", "source": ACTOR,
                        "reason": act["reason"], "continues": int(act["n"]), "message": msg.get("id")})
    return True


APPLY: dict[str, Callable[[dict[str, Any]], bool]] = {
    "close": _close,
    "surface": _surface,
    "escalate": _escalate,
    "escalate-handoff": _escalate_handoff,
    "continue": _continue,
}


def run(now_s: float | None = None, *, dry_run: bool = False, force: bool = False,
        cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """One reconciliation sweep (single-flight; throttled by interval_s unless force). Returns what it planned and did."""
    global _last_sweep
    now = CLOCK() if now_s is None else float(now_s)
    cfg = cfg or settings()
    report: dict[str, Any] = {"ran": False, "dryRun": bool(dry_run), "planned": [], "probed": [],
                              "closed": 0, "surfaced": 0, "continued": 0, "escalated": 0, "skippedStale": 0}
    if not cfg["enabled"] and not force:
        report["reason"] = "disabled"
        return report
    if not force and not dry_run and now - _last_sweep < cfg["interval_s"]:
        report["reason"] = "throttled"
        return report
    if not _sweep_lock.acquire(blocking=False):
        report["reason"] = "busy"
        return report
    try:
        if not dry_run:
            _last_sweep = now
        report["ran"] = True
        with store.lock:
            busy = _busy_threads()
            probes = _probe_candidates(now, cfg, busy)
        if dry_run:
            report["planned"].extend({"thread": tid, "action": "probe", "phase": "pr-refresh",
                                      "reason": f"refresh state of {repo}#{num}"} for tid, repo, num, _ in probes)
        elif probes:
            report["probed"] = _probe(probes, now)
        with store.lock:
            busy = _busy_threads()
            plans: list[dict[str, Any]] = []
            for tid, t in list(store.state["threads"].items()):
                if len(plans) >= cfg["batch_limit"]:
                    break
                act = plan_thread(tid, t, now, cfg, busy)
                if act:
                    plans.append(act)
        report["planned"].extend(plans)
        if dry_run:
            return report
        counts = {"close": "closed", "surface": "surfaced", "continue": "continued", "escalate": "escalated", "escalate-handoff": "escalated"}
        for act in plans:
            try:
                done = APPLY[act["action"]](act)
            except Exception as exc:          # one bad thread never stops the sweep
                store.log_decision({"thread": act["thread"], "decision": "zombie-reconciler-error", "source": ACTOR,
                                    "reason": f"{type(exc).__name__}: {exc}"[:300]})
                done = False
            act["applied"] = bool(done)
            if done:
                report[counts[act["action"]]] += 1
            elif act["action"] not in ("escalate",):
                report["skippedStale"] += 1
        if report["probed"] or any(a.get("applied") for a in plans):
            store.save_and_push()
        return report
    finally:
        _sweep_lock.release()


def reset() -> None:
    """Forget the last sweep time (tests, and an operator's forced run)."""
    global _last_sweep
    _last_sweep = 0.0
