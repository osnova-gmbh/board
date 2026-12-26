"""Occurrence times recorded on durable thread and run records."""

import datetime as dt
import math
from typing import Any

TIERS = ("ultrafast", "priority", "normal")
ORCH_POINTS = {"card-answered", "continue", "discarded-on-user-words", "message-sent", "start-when-changed",
               "start-when-discarded", "start-when-met", "thread-created", "wait-set"}


def timestamp(value: Any) -> float | None:
    if isinstance(value, str):
        try:
            stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return stamp.timestamp() if stamp.tzinfo else None
        except (ValueError, OverflowError):
            return None
    if type(value) in (float, int) and 0 < value < math.inf:
        return float(value)
    return None


def decision_source(entry: dict[str, Any]) -> str | None:
    source = entry.get("source")
    if source == "engine" and entry.get("id"):
        return "engine"
    if source == "orchestrator" and entry.get("decision") in ORCH_POINTS:
        return "orchestrator"
    return None


def pull_request(thread: dict[str, Any], ref: str, state: str, *, created: Any, merged: Any,
                 closed: Any, updated: Any, observed: str) -> None:
    """Store verified PR evidence by identity. Poll time is kept separate from occurrence time."""
    prs = thread.setdefault("lifecyclePrs", {})
    previous = prs.get(ref, {})
    record = dict(previous)
    if (created_at := timestamp(created)) is not None:
        record["createdAt"] = created_at
    revision = timestamp(updated) or timestamp(merged) or timestamp(closed)
    old_revision = previous.get("eventAt")
    fresh = old_revision is None or (revision is not None and revision >= old_revision)
    old_state = previous.get("state")
    confirmed_merge = state == "MERGED" and timestamp(merged) is not None
    if state and (old_state is None or old_state == state or confirmed_merge or (old_state != "MERGED" and fresh)):
        record["state"] = state
        if revision is not None and fresh:
            record["eventAt"] = revision
        if state == "MERGED" and (merged_at := timestamp(merged)) is not None:
            record["mergedAt"] = merged_at
        if state == "CLOSED" and (closed_at := timestamp(closed)) is not None and fresh:
            record["closedAt"] = closed_at
        elif state in ("OPEN", "MERGED"):
            record.pop("closedAt", None)
    if record != previous or ref not in prs:
        record["observedAt"] = observed
        prs[ref] = record

    dates = [p.get("createdAt") for p in prs.values()]
    if dates and all(d is not None for d in dates):
        thread["firstPrAt"], thread["lastPrAt"] = min(dates), max(dates)
    else:
        thread.pop("firstPrAt", None)
        thread.pop("lastPrAt", None)
    # A replacement takes over from an older PR. An observation without an occurrence time
    # cannot decide which of two differently dated PRs is the final one.
    latest = max(prs.values(), key=lambda p: p.get("createdAt", 0)) if len(prs) == 1 or all(dates) else None
    thread.pop("mergedAt", None)
    thread.pop("prClosedAt", None)
    if latest and latest.get("state") == "MERGED":
        thread["outcome"] = "merged"
        if "mergedAt" in latest:
            thread["mergedAt"] = latest["mergedAt"]
    elif thread.get("outcome") != "rejected":
        if latest and latest.get("state") == "CLOSED" and "closedAt" in latest:
            thread["prClosedAt"] = latest["closedAt"]
        thread["outcome"] = "closed" if thread.get("closedAt") or (latest and latest.get("state") == "CLOSED") else "open"


def reopen(thread: dict[str, Any]) -> None:
    if thread.get("outcome") in ("closed", "rejected"):
        thread["outcome"] = "open"
        thread.pop("closedAt", None)
        thread.pop("rejectedAt", None)
