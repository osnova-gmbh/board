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
                if r.get("ev") in ("call", "call-end"):
                    calls.append(r)
                elif r.get("ev") == "call-use":
                    uses.append(r)
        _cache.update(sig=sig, runs=runs, calls=calls, uses=uses)
    return _cache["runs"], _cache["calls"], _cache["uses"]


def asked_model(model: Any) -> str:
    """The model a run really ended on: "opus -> sonnet" (a planned run) is Sonnet's."""
    return str(model or "").split(" -> ")[-1].strip()


def _empty() -> dict[str, Any]:
    return {"runs": 0, "new": 0, "cacheWrite": 0, "output": 0, "cacheRead": 0, "reasoning": 0,
            "spend": None, "unpriced": False, "priceBySource": {}, "priceVersions": []}


def _add(row: dict[str, Any], u: dict[str, Any], engine: str, model: str) -> None:
    # a negative share (a baseline that moved between two cumulative logs) is not a saving: it counts as nothing
    row["new"] += max(0, int(u.get("in") or 0))
    row["cacheWrite"] += max(0, int(u.get("cw") or 0))
    row["output"] += max(0, int(u.get("out") or 0))
    row["cacheRead"] += max(0, int(u.get("cr") or 0))
    row["reasoning"] += max(0, int(u.get("re") or 0))
    source = usage.price_source(engine, model, u)
    if isinstance(u.get("usd"), (int, float)) and u["usd"] >= 0:
        parts = row["priceBySource"]
        parts[source] = round(parts.get(source, 0.0) + float(u["usd"]), 6)
    if source in usage.FALLBACK_PRICES or source in ("unpriced", "partial"):
        row["unpriced"] = True
    if (version := u.get("priceVersion")) and version not in row["priceVersions"]:
        row["priceVersions"].append(version)


def _finish(rows: dict[Any, dict[str, Any]], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    out = []
    for k, r in rows.items():
        out.append({**dict(zip(keys, k if isinstance(k, tuple) else (k,), strict=True)), **r})
    out.sort(key=lambda r: (-(r["spend"] or 0.0), -(r["new"] + r["cacheWrite"] + r["output"]), str(r.get(keys[0]))))
    return out


def _unique(rows: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """The rows in order, a call id's first row only (a call written twice is one call)."""
    seen: set[str] = set()
    for row in rows:
        key = row.get("callId")
        if key:
            if key in seen:
                continue
            seen.add(key)
        yield row


def prepare_calls(calls: list[dict[str, Any]], uses: list[dict[str, Any]]) -> dict[str, Any]:
    """What every unfiltered window reads of the engine calls, worked out once: each call's first row (its start, its
    end without figures, its figures) and which calls reported figures or ended without them."""
    call_rows = list(_unique([c for c in calls if c.get("ev") != "call-end"]))
    call_ends = list(_unique([c for c in calls if c.get("ev") == "call-end"]))
    uniq = list(_unique(uses))
    return {"callRows": call_rows, "uses": uniq,
            "reported": {c["callId"] for c in uniq if c.get("callId") and c.get("use")},
            "endedNoUsage": {c["callId"] for c in call_ends if c.get("callId")}}


def _within(at: Any, lo: float, hi: float) -> bool:
    return isinstance(at, (int, float)) and lo <= at < hi


def window(runs: dict[str, dict[str, Any]], calls: list[dict[str, Any]], uses: list[dict[str, Any]],
           lo: float, hi: float, filters: dict[str, list[str]] | None = None, *,
           resolved: dict[str, tuple[float | None, Any]] | None = None,
           prepared: dict[str, Any] | None = None) -> dict[str, Any]:
    """resolved: usage.resolve_own_runs(runs), when the caller already has it; prepared: prepare_calls(calls, uses),
    used when no filter is set (a filter selects the calls first)."""
    by: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_kind: dict[str, dict[str, Any]] = {}
    helpers: dict[tuple[str, str, str], dict[str, Any]] = {}
    total, no_figures, n_runs, suspect_runs = _empty(), 0, 0, 0
    no_figures_by_engine: dict[str, int] = {}
    coverage: dict[tuple[str, str, str], dict[str, Any]] = {}
    filters = {k: v for k, v in (filters or {}).items() if v}
    if resolved is None:
        resolved = usage.resolve_own_runs(runs)
    for rid, r in runs.items():
        if any(usage._value(r, k) not in v for k, v in filters.items()):
            continue
        at = r.get("end") if isinstance(r.get("end"), (int, float)) else None
        if at is None or not lo <= at < hi:
            continue
        n_runs += 1
        base_engine = str(r.get("engine") or "(unknown)")
        engine = base_engine + (" cloud" if r.get("where") == "cloud" else "")
        tier = str(r.get("serviceTier") or "(unknown)")
        label = asked_model(r.get("model")) or "(unknown)"
        c = coverage.setdefault((engine, label, tier), dict(reported=0, unreported=0, suspect=0, unpriced=0, fallback=0))
        if r.get("suspect"):
            suspect_runs += 1
            c["suspect"] += 1
            continue
        _, use = resolved.get(rid, (None, None))
        if not use:
            no_figures += 1
            c["unreported"] += 1
            no_figures_by_engine[engine] = no_figures_by_engine.get(engine, 0) + 1
            continue
        rkind = str(r.get("kind") or "work")
        krow = by_kind.setdefault(rkind, _empty())
        krow["runs"] += 1
        c["reported"] += 1
        sources = {usage.price_source(base_engine, m, u) for m, u in use.items()}
        c["fallback"] += bool(sources & usage.FALLBACK_PRICES)
        c["unpriced"] += bool(sources & {"unpriced", "partial"})
        for m, u in use.items():
            row = by.setdefault((engine, asked_model(m) or label, tier), _empty())
            row["runs"] += 1
            _add(row, u, base_engine, m)
            _add(krow, u, base_engine, m)
            _add(total, u, base_engine, m)

    if filters or prepared is None:
        if filters:
            selected = {c["callId"] for c in calls if c.get("callId") and all(usage._value(c, k) in v for k, v in filters.items())}
            calls = [c for c in calls if c.get("callId") in selected]
            uses = [c for c in uses if c.get("callId") in selected]
        prepared = prepare_calls(calls, uses)
    reported, ended_no_usage = prepared["reported"], prepared["endedNoUsage"]
    # only the calls of the window from here on: deduplicated once for every window, filtered to [lo, hi) here
    call_rows = [c for c in prepared["callRows"] if _within(c.get("at"), lo, hi)]
    win_uses = [c for c in prepared["uses"] if _within(c.get("at"), lo, hi)]
    used = len(win_uses)
    for c in win_uses:
        for m, u in (c.get("use") or {}).items():
            row = helpers.setdefault((str(c.get("kind") or "call"), str(c.get("engine") or "(unknown)"),
                                      asked_model(m) or "(unknown)"), _empty())
            row["runs"] += 1
            _add(row, u, str(c.get("engine") or ""), m)
            _add(total, u, str(c.get("engine") or ""), m)

    # Match legacy unkeyed calls (no callId) by same (kind, engine) within ±30s, tracking unmatched legacy separately
    # so historical pre-callId rows never inflate helpersWithoutFigures.
    unkeyed_uses: list[tuple[float, str, str]] = [
        (float(c["at"]), str(c.get("kind") or ""), str(c.get("engine") or ""))
        for c in win_uses if not c.get("callId")
    ]
    absent = 0
    failed_helpers = 0
    legacy_unkeyed = 0
    ncalls = 0
    for c in call_rows:
        cat = c.get("at")
        ncalls += 1
        cid = c.get("callId")
        if not cid:
            ck, ce = str(c.get("kind") or ""), str(c.get("engine") or "")
            matched_idx = next((i for i, (uat, uk, ue) in enumerate(unkeyed_uses)
                                if abs(uat - cat) <= 30 and (not ck or uk == ck) and (not ce or ue == ce)), None)
            if matched_idx is not None:
                unkeyed_uses.pop(matched_idx)
            else:
                legacy_unkeyed += 1
            continue
        if cid in reported:
            continue
        if cid in ended_no_usage:
            failed_helpers += 1
            continue
        absent += 1

    for item in [*by.values(), *by_kind.values(), *helpers.values(), total]:
        item["tokens"] = item["new"] + item["cacheWrite"] + item["output"]
        item["processedTokens"] = item["tokens"] + item["cacheRead"]
        item["knownUSD"] = usage.known_price(item["priceBySource"])
        fallback = [v for k, v in item["priceBySource"].items() if k in usage.FALLBACK_PRICES]
        item["fallbackUSD"] = round(sum(fallback), 6) if fallback else None
        item["spend"] = None if item["unpriced"] else item["knownUSD"]
    if no_figures or absent or suspect_runs or legacy_unkeyed:
        total["spend"] = None
    if not by and not helpers:
        total["tokens"] = total["processedTokens"] = None
    total["runs"] = n_runs
    all_helpers = _finish(helpers, ("kind", "engine", "model"))
    poll_helpers = [h for h in all_helpers if h["kind"] == "cloud-helper"]
    core_helpers = [h for h in all_helpers if h["kind"] != "cloud-helper"]
    return {
        "rows": _finish(by, ("engine", "model", "serviceTier")),
        "coverage": [dict(engine=e, model=model, serviceTier=tier, **c) for (e, model, tier), c in sorted(coverage.items())],
        "from": lo,
        "to": hi,
        "filters": filters,
        "byKind": _finish(by_kind, ("kind",)),
        "helpers": all_helpers,
        "coreHelpers": core_helpers,
        "pollHelpers": poll_helpers,
        "totals": total,
        "runsWithoutFigures": no_figures,
        "runsWithoutFiguresByEngine": no_figures_by_engine,
        "suspectRuns": suspect_runs,
        "helpersWithoutFigures": absent,
        "failedHelpers": failed_helpers,
        "legacyUnkeyedHelpers": legacy_unkeyed,
        "helperCalls": ncalls,
        "helperCallsWithFigures": used,
    }


def report(now: float | None = None, filters: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """The table for every window."""
    usage.ensure_backfill()
    now = time.time() if now is None else now
    with _lock:
        runs, calls, uses = _ledger()
    return {"asOf": int(now), "windows": [{"key": k, "label": label, "since": int(now - secs),
                                          **window(runs, calls, uses, now - secs, now, filters)} for k, label, secs in WINDOWS]}
