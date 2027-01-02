"""Half-open windows over a background snapshot. Review filters follow the review's own runs."""

from bisect import bisect_left
from typing import Any

from . import config, usage

Row = dict[str, Any]


def matches(r: Row, filters: dict[str, list[str]]) -> bool:
    return all(usage._value(r, k) in choices for k, choices in filters.items() if choices)


def matching(runs: list[Row], filters: dict[str, list[str]]) -> list[Row]:
    return [r for r in runs if matches(r, filters)]


def work_threads(facts: Row, lo: float, hi: float, filters: dict[str, list[str]]) -> set[str]:
    times = facts["runTimes"]
    runs = facts["runList"][bisect_left(times, lo) : bisect_left(times, hi)]
    return {r["thread"] for r in matching(runs, filters) if r.get("kind") == "work" and r.get("thread") and r["thread"] not in config.ORCH_LIKE}


def review_threads(facts: Row, lo: float, hi: float, filters: dict[str, list[str]]) -> set[str]:
    latest = {}
    active = set()
    for r in facts["runList"]:
        if r["at"] >= hi:
            break
        if r.get("kind") == "review":
            latest[r.get("thread")] = r
            if r["at"] >= lo:
                active.add(r.get("thread"))
    return {
        r["thread"]
        for r in matching(facts["runList"], filters)
        if r.get("thread") and r.get("kind") == "review" and (lo <= r["at"] < hi or (r.get("thread") not in active and latest.get(r.get("thread")) is r))
    }
