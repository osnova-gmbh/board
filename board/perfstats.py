"""Performance and latency for the stats page (GET /api/stats/performance): runs finished per bucket, the decision
engine's answer time (p50 and p95 of each decision's ``engine_secs``) and each engine's health (runs, failures, median
run time). Counts and seconds only, never what a run or a decision said.

Pure: it reads the run ledger and decision lines the stats cache already holds and returns a new dict, so it takes no
lock and does no I/O; the route calls it on the request thread from a snapshot.
"""
from __future__ import annotations

import math
import time
from typing import Any

from . import store, usage

FAILED = frozenset({"failed", "error", "killed", "timeout", "crashed"})
DECISION_KINDS = ("engine",)


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile (the rule board/measurements.py uses), None for no values."""
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s), max(1, math.ceil(len(s) * p))) - 1]


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 else None


def _starts(period: str, now: float) -> tuple[list[float], int]:
    n, size = usage.PERIODS.get(period, usage.PERIODS["week"])
    lt = time.localtime(now)
    if size == 3600:
        top = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, 0, 0, 0, 0, -1))
        return [top - (n - 1 - i) * 3600 for i in range(n)], size
    return [time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - (n - 1 - i), 0, 0, 0, 0, 0, -1)) for i in range(n)], size


def _label(at: float, size: int) -> str:
    return time.strftime("%H:00" if size == 3600 else "%b %d", time.localtime(at))


def report(runs: dict[str, dict[str, Any]], decisions: list[dict[str, Any]], period: str = "week",
           now: float | None = None) -> dict[str, Any]:
    period = period if period in usage.PERIODS else "week"
    now = time.time() if now is None else now
    starts, size = _starts(period, now)
    begin, finish = starts[0], starts[-1] + size
    n = len(starts)

    def bucket(at: float) -> int | None:
        if not begin <= at < finish:
            return None
        return max(0, min(n - 1, int((at - begin) // size)))

    started = [0] * n
    finished = [0] * n
    failed = [0] * n
    lat: list[list[float]] = [[] for _ in range(n)]
    engines: dict[str, dict[str, Any]] = {}
    for r in list((runs or {}).values()):
        at = _num(r.get("at"))
        b = None if at is None else bucket(at)
        if at is None or b is None:
            continue
        started[b] += 1
        eng = str(r.get("engine") or "(unknown)")
        row = engines.setdefault(eng, {"engine": eng, "runs": 0, "finished": 0, "failed": 0, "secs": []})
        row["runs"] += 1
        outcome = str(r.get("outcome") or "")
        end = _num(r.get("end"))
        if end is not None or outcome:
            row["finished"] += 1
            eb = bucket(end) if end is not None else b
            if eb is not None:
                finished[eb] += 1
            if outcome in FAILED:
                row["failed"] += 1
                if eb is not None:
                    failed[eb] += 1
            if end is not None and end >= at:
                row["secs"].append(end - at)
    every: list[float] = []
    for d in list(decisions or []):
        if d.get("source") not in DECISION_KINDS:
            continue
        secs = _num(d.get("engine_secs"))
        at = store.ts(d.get("at"))
        b = bucket(at) if at else None
        if secs is None or b is None:
            continue
        lat[b].append(secs)
        every.append(secs)
    health = []
    for row in engines.values():
        secs = row.pop("secs")
        health.append({**row, "failRate": round(row["failed"] / row["finished"], 4) if row["finished"] else None,
                       "medianSecs": percentile(secs, 0.5), "p95Secs": percentile(secs, 0.95)})
    health.sort(key=lambda h: (-h["runs"], h["engine"]))
    buckets = [{"label": _label(s, size), "at": s, "started": started[i], "finished": finished[i], "failed": failed[i],
                "decisions": len(lat[i]), "p50": percentile(lat[i], 0.5), "p95": percentile(lat[i], 0.95)}
               for i, s in enumerate(starts)]
    return {"period": period, "asOf": now, "buckets": buckets,
            "latency": {"n": len(every), "p50": percentile(every, 0.5), "p95": percentile(every, 0.95)},
            "engines": health}
