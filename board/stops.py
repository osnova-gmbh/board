"""Unified thread blocker projection and legacy stop-field migration.

Five blocker values: none (""), rest, wait, hold, needs. Page states remain
working/needs/done. No 24h auto-expiry timers, deadlines, releases or escalations
are manufactured here: missing clocks stay empty.
The order is explicit so overlapping fields project deterministically onto a
single Effective / block representation.
"""
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from datetime import datetime, UTC
from typing import Any, Literal, cast

from . import textrules

Blocker = Literal["", "rest", "wait", "hold", "needs"]
_VALID_BLOCKERS: frozenset[str] = frozenset({"rest", "wait", "hold", "needs"})


@dataclass(frozen=True)
class Facts:
    running: bool = False
    deciding: bool = False
    summarizing: bool = False
    queued: bool = False
    permission: bool = False
    watchdog_at: str = ""


@dataclass(frozen=True)
class Effective:
    state: Literal["working", "needs", "done"]
    blocker: Blocker = ""
    kind: str = ""
    owner: str = ""
    until: str = ""
    since: str = ""
    why: str = ""


NO_FACTS = Facts()


def pending_ask(t: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return the thread's pending held step/cards ask (`pendingAsk`, falling back to legacy `heldAsk`)."""
    if not isinstance(t, Mapping):
        return None
    for key in ("pendingAsk", "heldAsk"):
        val = t.get(key)
        if isinstance(val, dict) and val:
            return val
    return None


def set_pending_ask(t: MutableMapping[str, Any], value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Store a pending ask canonically under `pendingAsk` and remove any legacy `heldAsk` key."""
    t.pop("heldAsk", None)
    if isinstance(value, dict) and value:
        t["pendingAsk"] = value
        return value
    t.pop("pendingAsk", None)
    return None


def pop_pending_ask(t: MutableMapping[str, Any]) -> dict[str, Any] | None:
    """Remove and return any pending ask from `pendingAsk` or legacy `heldAsk`."""
    cur = t.pop("pendingAsk", None)
    old = t.pop("heldAsk", None)
    if isinstance(cur, dict) and cur:
        return cur
    if isinstance(old, dict) and old:
        return old
    return None


def normalize_thread(
    t: MutableMapping[str, Any],
    messages: list[dict[str, Any]] | None = None,
    *,
    now_iso: str = "",
) -> bool:
    """Migrate legacy `held` and `heldAsk` fields on read without fabricating any expiry timers.

    - Legacy truthy `t["held"]` becomes a standard user stop-hold (`t["hold"]` with
      `by="user"`, `stop=True`, `legacyProposal=True`) if no hold record already exists,
      and any non-worktree message in state `"held"` for that thread becomes `"queued"`.
    - Legacy falsy `t["held"]` is stripped cleanly.
    - Legacy `t["heldAsk"]` is moved to canonical `t["pendingAsk"]`.
    Returns True if the thread (or its messages) was modified.
    """
    changed = False
    if "held" in t:
        was_held = bool(t.pop("held", None))
        changed = True
        if was_held:
            if not isinstance(t.get("hold"), dict):
                why = str(t.get("needs") or "").strip()
                if not why or textrules.is_none(why):
                    why = "legacy proposal awaits start or discard"
                at = str(t.get("updated") or t.get("created") or now_iso or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
                t["hold"] = {"why": why[:200], "by": "user", "at": at, "stop": True, "legacyProposal": True}
                if t.get("status") != "done" and t.get("run") != "running":
                    t["status"] = "need"
            tid = t.get("id")
            if tid and isinstance(messages, list):
                pending_wt = t.get("localWorktreePending")
                for m in messages:
                    if (isinstance(m, dict) and m.get("thread") == tid
                            and m.get("state") == "held" and m.get("id") != pending_wt):
                        m["state"] = "queued"
    if "heldAsk" in t:
        old_ask = t.pop("heldAsk", None)
        changed = True
        if isinstance(old_ask, dict) and old_ask and not isinstance(t.get("pendingAsk"), dict):
            t["pendingAsk"] = old_ask
    return changed


def normalize_state(state: MutableMapping[str, Any], *, now_iso: str = "") -> bool:
    """Normalize all threads in a loaded state snapshot (from state.json or SQLite board.db)."""
    threads = state.get("threads")
    if not isinstance(threads, Mapping):
        return False
    messages = state.get("messages")
    msg_list = messages if isinstance(messages, list) else None
    changed = False
    for tid, t in threads.items():
        if isinstance(t, MutableMapping):
            if "id" not in t and isinstance(tid, str):
                t["id"] = tid
            if normalize_thread(t, msg_list, now_iso=now_iso):
                changed = True
    return changed


def effective_state(t: Mapping[str, Any], now: float, facts: Facts = NO_FACTS) -> Effective:
    """Pure projection at an explicit epoch time; never resolves a condition or changes t.

    Past deadlines remain visible until their existing consumer clears them.
    Missing clocks stay empty: no auto-expiry policy is manufactured here.
    Supports both an explicit unified `block` slot and existing blocker fields
    (including folded `pendingAsk` / legacy `heldAsk`).
    """
    def obj(key: str) -> Mapping[str, Any]:
        value = t.get(key)
        return value if isinstance(value, Mapping) else {}

    def result(blocker: Literal["rest", "wait", "hold", "needs"], kind: str,
               owner: str, data: Mapping[str, Any], why: Any = "", until: str = "") -> Effective:
        return Effective("needs" if owner == "user" else "working", blocker, kind, owner,
                         until or str(data.get("until") or ""), str(data.get("at") or data.get("set") or data.get("since") or ""),
                         str(why or data.get("why") or data.get("text") or ""))

    if t.get("status") == "done":
        return Effective("done")
    if facts.permission:
        return result("needs", "permission", "user", {})
    if facts.running or facts.deciding or facts.summarizing or facts.queued:
        return Effective("working", owner="board", kind="activity", until=facts.watchdog_at)
    block = obj("block")
    if block and str(block.get("blocker") or "") in _VALID_BLOCKERS:
        blocker_name = cast(Literal["rest", "wait", "hold", "needs"], str(block["blocker"]))
        owner = str(block.get("owner") or ("user" if blocker_name == "needs" else "board"))
        kind = str(block.get("kind") or blocker_name)
        return result(blocker_name, kind, owner, block, block.get("why") or "", str(block.get("until") or ""))
    if obj("handoff"):
        return result("needs", "review-limit" if obj("reviewLimit") else "handoff", "orchestrator",
                      obj("handoff"), obj("handoff").get("item"))
    if obj("reviewLimit"):
        review = obj("reviewLimit")
        return result("needs", "review-limit", "orchestrator", review,
                      f"review limit reached for {review.get('kind') or 'review'}")
    if obj("limit"):
        limit = obj("limit")
        fallback = f"usage limit resets: {limit['when']}" if limit.get("when") else "waiting for usage limit reset"
        return result("rest", str(limit.get("rest") or "usage-limit"), "board", limit,
                      limit.get("why") or limit.get("text") or fallback)
    if obj("hold"):
        return result("hold", "hold", "user" if obj("hold").get("by") == "user" else "orchestrator", obj("hold"))
    if obj("startWhen"):
        sw = obj("startWhen")
        return result("needs" if sw.get("blocked") else "wait", "start", "user" if sw.get("blocked") else "board",
                      sw, sw.get("blocked") or sw.get("text"))
    if obj("waitFor"):
        return result("wait", "condition", "board", obj("waitFor"))
    if t.get("waitingReview") or t.get("waitingProbe"):
        kind = "review" if t.get("waitingReview") else "probe"
        child = t.get("waitingReview") or t.get("waitingProbe")
        return result("wait", kind, "board", {}, f"waiting for {kind} {child}")
    if obj("waitingWinVerify"):
        wv = obj("waitingWinVerify")
        branch = str(wv.get("branch") or "")
        sha = str(wv.get("sha") or "")[:10]
        label = f"waiting for Windows staging verification ({branch}@{sha})" if branch and sha else "waiting for Windows staging verification"
        return result("wait", "win-verify", "board", wv, label)
    if t.get("complete"):
        return result("needs", "accept", "user", {})
    snooze = str(t.get("snoozeUntil") or "")
    try:
        snooze_at = datetime.strptime(snooze, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        snooze_at = 0.0
    if snooze_at > now:
        return result("hold", "snooze", "user", {}, until=snooze)
    park = obj("parked")
    if park:
        outside = park.get("on") in ("outside", "board")
        return result("wait" if outside else "needs", "park", "board" if outside else "user", park, park.get("note"))
    ask = pending_ask(t)
    if ask:
        return result("needs", "pending-ask", "user", ask, ask.get("q") or ask.get("text") or ask.get("why"))
    if not textrules.is_none(t.get("needs")):
        return result("needs", "question", "user", {}, t.get("needs"))
    return result("needs", "idle", "user", {}, "nothing is going and nothing is asked")


def block_of(t: Mapping[str, Any], now: float, facts: Facts = NO_FACTS) -> dict[str, str] | None:
    """Single canonical `block` dictionary derived from `effective_state`, or None when not blocked."""
    eff = effective_state(t, now, facts)
    if not eff.blocker:
        return None
    return {
        "blocker": eff.blocker,
        "kind": eff.kind,
        "owner": eff.owner,
        "until": eff.until,
        "since": eff.since,
        "why": eff.why,
    }
