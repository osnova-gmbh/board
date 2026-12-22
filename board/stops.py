"""Observational stop projection. Legacy flags remain authoritative.

Five blocker values: none (""), rest, wait, hold, needs. Page states remain
working/needs/done. No deadlines, releases or escalations are manufactured here.
The order is explicit so overlapping legacy flags can be replayed deterministically.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, UTC
from typing import Any, Literal

from . import textrules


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
    blocker: Literal["", "rest", "wait", "hold", "needs"] = ""
    kind: str = ""
    owner: str = ""
    until: str = ""
    since: str = ""
    why: str = ""


NO_FACTS = Facts()


def effective_state(t: Mapping[str, Any], now: float, facts: Facts = NO_FACTS) -> Effective:
    """Pure projection at an explicit epoch time; never resolves a condition or changes t.

    Past legacy deadlines remain visible until their existing consumer clears them.
    Missing clocks stay empty: adding expiry policy belongs to migration step 4.
    Legacy held is reported as needs/start, rather than a sixth blocker.
    """
    def obj(key: str) -> Mapping[str, Any]:
        value = t.get(key)
        return value if isinstance(value, Mapping) else {}

    def result(blocker: Literal["rest", "wait", "hold", "needs"], kind: str,
               owner: str, data: Mapping[str, Any], why: Any = "", until: str = "") -> Effective:
        return Effective("needs" if owner == "user" else "working", blocker, kind, owner,
                         until or str(data.get("until") or ""), str(data.get("at") or data.get("set") or ""),
                         str(why or data.get("why") or data.get("text") or ""))

    if t.get("status") == "done":
        return Effective("done")
    if facts.permission:
        return result("needs", "permission", "user", {})
    if facts.running or facts.deciding or facts.summarizing or facts.queued:
        return Effective("working", owner="board", kind="activity", until=facts.watchdog_at)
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
    if obj("slotWait"):
        return result("wait", "slot", "board", obj("slotWait"))
    if t.get("held"):
        return result("needs", "start", "user", {}, "legacy proposal awaits start or discard")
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
    if not textrules.is_none(t.get("needs")):
        return result("needs", "question", "user", {}, t.get("needs"))
    return result("needs", "idle", "user", {}, "nothing is going and nothing is asked")
