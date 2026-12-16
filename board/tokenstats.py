"""Tokens and spend per engine and model, for the last day and the last seven days (the stats page's "tokens and
spend" table, GET /api/stats/tokens).

Every number is a run's (or a short engine call's) *own* share, never a running total (usage.TokenCount):
- new input: tokens the model read for the first time; cache writes: tokens it stored for later; output: tokens it wrote;
  cache reads: tokens it read again from the cache (the biggest figure and the cheapest: a tenth of an input token);
- spend: the dollars at API list prices where the run's log gives them (Claude's own costUSD, Pi's provider cost, a cloud
  run's priced turn). Codex reports tokens only, so its spend is empty, not zero, and a total says it leaves it out;
- a run counts at the time it ended (a run still going has no figures yet), a call at the time it was made;
- runs whose log gave no figures (an old Claude log without per-result shares, a run that failed to start, a Codex or
  Pi run from before the runners wrote them) are counted as "runs without figures", never guessed;
- the short calls the board makes itself (the decision engine, summaries, the cloud helper) are listed apart as helpers.
It reads only counts: nothing a run said.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
import os
import threading
import time
from typing import Any

from . import usage

WINDOWS = (("1d", "last 24 hours", 86400), ("7d", "last 7 days", 7 * 86400))
_lock = threading.Lock()
_cache: dict[str, Any] = {"sig": None, "runs": {}, "calls": [], "uses": []}


def _ledger() -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """(runs, call lines, call-use lines) of the ledger, read again only when the file changed."""
    try:
        st = os.stat(usage.LEDGER)
        sig: Any = (str(usage.LEDGER), st.st_size, st.st_mtime_ns)
    except OSError:
        return {}, [], []
    if _cache["sig"] != sig:
        runs, _ = usage.load()
        calls, uses = [], []
        with open(usage.LEDGER, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "call" not in line or not line.endswith("\n"):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict):
                    continue
                if r.get("ev") == "call":
                    calls.append(r)
                elif r.get("ev") == "call-use":
                    uses.append(r)
        _cache.update(sig=sig, runs=runs, calls=calls, uses=uses)
    return _cache["runs"], _cache["calls"], _cache["uses"]


def asked_model(model: Any) -> str:
    """The model a run really ended on: "opus -> sonnet" (a planned run) is Sonnet's."""
    return str(model or "").split(" -> ")[-1].strip()


def _empty() -> dict[str, Any]:
    return {"runs": 0, "new": 0, "cacheWrite": 0, "output": 0, "cacheRead": 0, "spend": None, "unpriced": False}


def _add(row: dict[str, Any], u: dict[str, Any]) -> None:
    row["new"] += int(u.get("in") or 0)
    row["cacheWrite"] += int(u.get("cw") or 0)
    row["output"] += int(u.get("out") or 0)
    row["cacheRead"] += int(u.get("cr") or 0)
    if isinstance(u.get("usd"), (int, float)):
        row["spend"] = round((row["spend"] or 0.0) + float(u["usd"]), 6)
    elif any(u.get(k) for k in ("in", "cw", "out", "cr")):
        row["unpriced"] = True


def _finish(rows: dict[Any, dict[str, Any]], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    out = []
    for k, r in rows.items():
        out.append({**dict(zip(keys, k if isinstance(k, tuple) else (k,), strict=True)), **r})
    out.sort(key=lambda r: (-(r["spend"] or 0.0), -(r["new"] + r["cacheWrite"] + r["output"]), str(r.get(keys[0]))))
    return out


def window(runs: dict[str, dict[str, Any]], calls: list[dict[str, Any]], uses: list[dict[str, Any]],
           lo: float, hi: float) -> dict[str, Any]:
    by: dict[tuple[str, str], dict[str, Any]] = {}
    helpers: dict[tuple[str, str, str], dict[str, Any]] = {}
    total, no_figures, n_runs = _empty(), 0, 0
    for r in runs.values():
        at = r.get("end") if isinstance(r.get("end"), (int, float)) else None
        if at is None or not lo <= at < hi:
            continue
        n_runs += 1
        engine = str(r.get("engine") or "(unknown)") + (" cloud" if r.get("where") == "cloud" else "")
        use = r.get("use") if isinstance(r.get("use"), dict) else None
        if not use:
            no_figures += 1
            continue
        for m, u in use.items():
            row = by.setdefault((engine, asked_model(m) or asked_model(r.get("model")) or "(unknown)"), _empty())
            row["runs"] += 1
            _add(row, u)
            _add(total, u)
    def unique(rows: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
        seen = set()
        for row in rows:
            key = row.get("callId")
            if key and key in seen:
                continue
            seen.add(key)
            yield row
    calls, uses = list(unique(calls)), list(unique(uses))
    reported = {c["callId"] for c in uses if c.get("callId") and c.get("use")}
    absent = sum(1 for c in calls if lo <= c.get("at", 0) < hi and c.get("callId") not in reported)
    ncalls = sum(1 for c in calls if isinstance(c.get("at"), (int, float)) and lo <= c["at"] < hi)
    used = 0
    for c in uses:
        if not (isinstance(c.get("at"), (int, float)) and lo <= c["at"] < hi):
            continue
        used += 1
        for m, u in (c.get("use") or {}).items():
            row = helpers.setdefault((str(c.get("kind") or "call"), str(c.get("engine") or "(unknown)"),
                                      asked_model(m) or "(unknown)"), _empty())
            row["runs"] += 1
            _add(row, u)
            _add(total, u)
    for item in [*by.values(), *helpers.values(), total]:
        item["tokens"] = item["new"] + item["cacheWrite"] + item["output"]
        item["knownUSD"] = item["spend"]
        if item["unpriced"]:
            item["spend"] = None
    if no_figures or absent:
        total["spend"] = None
    total["runs"] = n_runs
    return {"rows": _finish(by, ("engine", "model")), "helpers": _finish(helpers, ("kind", "engine", "model")),
            "totals": total, "runsWithoutFigures": no_figures, "helpersWithoutFigures": absent, "helperCalls": ncalls, "helperCallsWithFigures": used}


def report(now: float | None = None) -> dict[str, Any]:
    """The table for every window."""
    usage.ensure_backfill()
    now = time.time() if now is None else now
    with _lock:
        runs, calls, uses = _ledger()
    return {"asOf": int(now), "windows": [{"key": k, "label": label, "since": int(now - secs),
                                          **window(runs, calls, uses, now - secs, now)} for k, label, secs in WINDOWS]}
