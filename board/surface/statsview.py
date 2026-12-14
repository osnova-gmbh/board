"""What the stats page shows: the board's goal metrics over a period, as daily (or hourly, weekly) series, with filters
and a baseline to compare with. Everything is read from the precomputed facts (board/statscache.py): a request never
reads a log, the ledger or the state.

The four lead metrics, and how each is counted (the page says the same under each chart):
- threads finished: work threads whose goal the decision engine judged reached ("complete"), each counted once per
  period, per day on the days it was judged;
- your decisions per thread: decisions that reached the user (board/stats.py: the engine asked or paused, the
  orchestrator asked, a permission card, a failed run, accept as done) on the work threads that ran in the period,
  divided by those threads;
- cost per finished thread: API-list-price dollars of the work runs and the decision engine's calls on work threads in
  the period, divided by the threads finished in it. A run's dollars are the sum of its result lines' own cost
  (model_usage_since_last_result), else the last running total of its log, never a sum of running totals; a run counts
  on the day it started. Codex and Pi runs log no cost. Probes (the board's own checks) are in the total and the chart,
  not in the cost per finished thread;
- review value: answered reviews by what they found: a defect (must-fix items, then a fix run followed), must-fix items
  with no fix, nothing, or only should-fix notes; and what the review runs cost (each once) per defect found.

Filters (engine, model, effort, repository, local or cloud, thread kind) keep the runs that match, and the threads
that have a matching run in the period (else their latest run before it). A review is a thread of its own and follows
its own runs: the reviewer's model, effort and so on, and kind "review". Totals count a thread once; a day's bar
counts it on every day it worked, so the bars add up to more threads than the total says.
"""
from __future__ import annotations

import bisect
import time
from typing import Any

from .. import periods, statscache, usage

DIMS = usage.DIMS
PERIOD_DAYS = {"today": 1, "7d": 7, "30d": 30}
MAX_DAYS = 400
# the lead cards: (key, where it is in the totals, which way is better: +1 more, -1 less)
LEADS = {"finishedPerDay": 1, "decisionsPerThread": -1, "spendPerFinished": -1, "reviewCostPerCatch": -1}
REVIEW_CLASSES = ("caught", "mustFixNoFix", "nothing", "other")
KINDS = ("work", "review", "orchestrator", "probe")
LEGACY_NOTE = "written by hand: it holds only the numbers its overnight window had"


def _day(t: float, add: int = 0) -> float:
    lt = time.localtime(t)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + add, 0, 0, 0, 0, 0, -1))


def _hour(t: float, add: int = 0) -> float:
    lt = time.localtime(t)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour + add, 0, 0, 0, 0, -1))


def _fmt(t: float, f: str) -> str:
    return time.strftime(f, time.localtime(t))


def _r(v: float | None, k: int = 2) -> float | None:
    return round(v, k) if v is not None else None


# ---- the query -----------------------------------------------------------------------------------------------------

def query(q: dict[str, list[str]], now: float | None = None) -> dict[str, Any]:
    """The period, filters and baseline a request names: period=today|7d|30d|custom (custom: from= and to=, local days,
    "to" included), engine=, model=, effort=, repo=, where=, kind= (each may repeat), baseline=<id>."""
    now = time.time() if now is None else now
    period = (q.get("period") or ["7d"])[0]
    if period == "custom":
        try:
            a = periods.parse_time((q.get("from") or [""])[0], 0) if (q.get("from") or [""])[0] else 0
            b = periods.parse_time((q.get("to") or [""])[0], 0) if (q.get("to") or [""])[0] else 0
        except ValueError as e:
            raise ValueError("from and to are days like 2026-12-13") from e
        if not a or not b:
            raise ValueError("a custom period needs from and to")
        lo = _day(a)
        hi = min(_day(b, 1), now)
        if hi <= lo:
            raise ValueError("the period ends before it starts")
        if hi - lo > MAX_DAYS * 86400:
            raise ValueError(f"the period is longer than {MAX_DAYS} days")
    else:
        period = period if period in PERIOD_DAYS else "7d"
        days = PERIOD_DAYS[period]
        lo, hi = _day(now, 1 - days), now
    span = hi - lo
    bucket = "hour" if span <= 86400 + 3600 else "day" if span <= 92 * 86400 else "week"
    flt = {d: sorted({str(x) for x in q.get(d) or [] if x}) for d in DIMS}
    return {"period": period, "lo": lo, "hi": hi, "days": span / 86400, "bucket": bucket,
            "filters": {k: v for k, v in flt.items() if v}, "baseline": (q.get("baseline") or [""])[0],
            "by": (q.get("by") or ["model"])[0] if (q.get("by") or ["model"])[0] in DIMS else "model"}


def buckets(lo: float, hi: float, kind: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if kind == "hour":
        t = _hour(lo)
        while t < hi:
            e = _hour(t, 1)
            out.append({"lo": t, "hi": e, "label": _fmt(t, "%H:00"), "tip": _fmt(t, "%a %d %b %Y, %H:00") + "–" + _fmt(e, "%H:00")})
            t = e
    elif kind == "day":
        t = _day(lo)
        while t < hi:
            e = _day(t, 1)
            out.append({"lo": t, "hi": e, "label": _fmt(t, "%d %b"), "tip": _fmt(t, "%a %d %b %Y")})
            t = e
    else:                                    # weeks, from the Monday on or before the start
        t = _day(lo, -time.localtime(lo).tm_wday)
        while t < hi:
            e = _day(t, 7)
            out.append({"lo": t, "hi": e, "label": _fmt(t, "%d %b"),
                        "tip": "week of " + _fmt(t, "%a %d %b %Y") + " to " + _fmt(_day(t, 6), "%a %d %b")})
            t = e
    return out


# ---- the facts, indexed once per build ------------------------------------------------------------------------------

def _index(facts: dict[str, Any]) -> dict[str, Any]:
    idx = facts["idx"].get("view")
    if idx is not None:
        return idx
    runs = facts["runList"]
    st = facts["stats"]
    dec = facts["decisions"]
    by_thread: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        by_thread.setdefault(str(r.get("thread")), []).append(r)
    kind_of = {t: str(rs[-1].get("kind") or "work") for t, rs in by_thread.items()}
    work_at: dict[str, list[float]] = {}
    for r in runs:
        if r.get("kind") == "work":
            work_at.setdefault(str(r.get("thread")), []).append(r["at"])
    fixed = {str(d.get("from")) for d in dec if d.get("decision") == "review-fixed"}
    found = {str(d.get("from")) for d in dec if d.get("decision") == "review-findings"}
    reopened = {str(d.get("thread")) for d in dec if d.get("decision") == "review-findings" and d.get("reopens")}
    results = sorted((d for d in dec if d.get("decision") == "review-result"), key=periods._at)
    complete = sorted((periods._at(d), str(d.get("thread"))) for d in dec if d.get("decision") == "complete")
    engine = sorted((periods._at(d), str(d.get("thread") or ""), float(d["cost_usd"])) for d in dec
                    if isinstance(d.get("cost_usd"), (int, float)) and not d.get("cost_dup"))
    events = sorted(st["events"], key=lambda e: e["at"])
    failovers = sorted(st.get("failovers") or [], key=lambda x: x["at"])
    answers = sorted(st.get("answers") or [], key=lambda x: x["at"])       # how the user answered: "click" or "typed"

    def fix_followed(d: dict[str, Any]) -> bool:
        rt, at = str(d.get("from") or ""), periods._at(d)
        if rt in fixed:
            return True
        if "must_count" in d:
            return False
        return any(at <= x < at + 86400 for x in work_at.get(str(d.get("thread")), ()))

    def nothing(d: dict[str, Any]) -> bool:
        if d.get("failed"):
            return False
        if isinstance(d.get("should_count"), int):
            return periods._must(d) == 0 and d["should_count"] == 0
        return periods._must(d) == 0 and str(d.get("from")) not in found

    classed = []
    for d in results:
        must = periods._must(d) > 0
        cls = ("caught" if fix_followed(d) else "mustFixNoFix") if must else "nothing" if nothing(d) else "other"
        classed.append({"at": periods._at(d), "thread": str(d.get("thread")), "from": str(d.get("from")), "class": cls,
                        "passed": bool(d.get("passed")), "estimated": must and "must_count" not in d and cls == "caught"})
    idx = {
        "runs": runs, "runAt": [r["at"] for r in runs], "byThread": by_thread, "kindOf": kind_of,
        "events": events, "eventAt": [e["at"] for e in events],
        "complete": complete, "completeAt": [c[0] for c in complete],
        "engine": engine, "engineAt": [c[0] for c in engine],
        "reviews": classed, "reviewAt": [c["at"] for c in classed], "reopened": reopened,
        "failovers": failovers, "failoverAt": [x["at"] for x in failovers],
        "answers": answers, "answerAt": [x["at"] for x in answers],
        "firstRun": runs[0]["at"] if runs else 0,
    }
    facts["idx"]["view"] = idx
    return idx


def _slice(items: list[Any], keys: list[float], lo: float, hi: float) -> list[Any]:
    return items[bisect.bisect_left(keys, lo):bisect.bisect_left(keys, hi)]


# ---- the numbers of one window --------------------------------------------------------------------------------------

def work_threads(facts: dict[str, Any], lo: float, hi: float, flt: dict[str, list[str]]) -> set[str]:
    """The work threads that ran in [lo, hi) with a run the filters keep."""
    ix = _index(facts)
    f = {d: set(v) for d, v in flt.items() if v}
    return {str(r.get("thread")) for r in _slice(ix["runs"], ix["runAt"], lo, hi)
            if r.get("kind") == "work" and all(usage._value(r, d) in vals for d, vals in f.items())}


def numbers(facts: dict[str, Any], lo: float, hi: float, flt: dict[str, list[str]],
            since: float | None = None, of: set[str] | None = None) -> dict[str, Any]:
    """The metrics over [lo, hi) for the runs and threads the filters keep. since, of: a day's bar inside a longer
    period (since: where the period began; of: the work threads that ran in it). Then a thread is finished on the day
    of its first "complete" in the period, and a decision counts on the day it happened, whichever day its thread
    worked: so the bars add up to the period's numbers."""
    ix = _index(facts)
    days = max((hi - lo) / 86400, 1e-9)
    f = {d: set(v) for d, v in flt.items() if v}
    inside = _slice(ix["runs"], ix["runAt"], lo, hi)

    def run_ok(r: dict[str, Any]) -> bool:
        return all(usage._value(r, d) in vals for d, vals in f.items())

    rs = [r for r in inside if run_ok(r)] if f else list(inside)
    in_window: dict[str, list[dict[str, Any]]] = {}
    for r in inside:
        in_window.setdefault(str(r.get("thread")), []).append(r)
    memo: dict[str, bool] = {}

    def thread_ok(t: str) -> bool:
        """The thread has a matching run in the window, else its latest run before the window's end matches."""
        if not f:
            return True
        if t in memo:
            return memo[t]
        mine = in_window.get(t)
        if mine:
            ok = any(run_ok(r) for r in mine)
        else:
            own = ix["byThread"].get(t) or []
            i = bisect.bisect_left([r["at"] for r in own], hi) - 1 if own else -1
            ok = i >= 0 and run_ok(own[i])
        memo[t] = ok
        return ok

    work = [r for r in rs if r.get("kind") == "work"]
    wt = {str(r.get("thread")) for r in work}
    n = len(wt)
    kinds = {k: sum(float(r.get("spend") or 0) for r in rs if r.get("kind") == k) for k in KINDS}
    eng = 0.0
    eng_work = 0.0
    for _at, t, usd in _slice(ix["engine"], ix["engineAt"], lo, hi):
        if thread_ok(t):
            eng += usd
            if ix["kindOf"].get(t, "work") == "work":
                eng_work += usd
    kinds["engine"] = eng
    spend = sum(kinds.values())
    work_spend = kinds["work"] + eng_work
    first: dict[str, float] = {}
    for a, t in _slice(ix["complete"], ix["completeAt"], lo if since is None else since, hi):
        if t not in first:
            first[t] = a
    fin = {t for t, a in first.items() if a >= lo and thread_ok(t)}
    ev = [e for e in _slice(ix["events"], ix["eventAt"], lo, hi) if e["thread"] in (wt if of is None else of)]
    why: dict[str, int] = {}
    for e in ev:
        why[e["why"]] = why.get(e["why"], 0) + 1
    # a review is filtered by its own runs (its reviewer's engine, model, effort, folder, local or cloud, and kind), like
    # every other run: so the review card and the cost chart's review segment agree under every filter, and "kind: work"
    # leaves no reviews. Its cost is what the review runs started in the window cost, each run once.
    rv = [x for x in _slice(ix["reviews"], ix["reviewAt"], lo, hi) if thread_ok(x["from"])]
    cls = {k: sum(1 for x in rv if x["class"] == k) for k in REVIEW_CLASSES}
    rcost = kinds["review"]
    turns = [r["agentTurns"] for r in work if isinstance(r.get("agentTurns"), int)]
    turn_threads = {str(r.get("thread")) for r in work if isinstance(r.get("agentTurns"), int)}
    passed = sum(1 for x in rv if x["passed"])
    moves: dict[str, int] = {}
    for x in _slice(ix["failovers"], ix["failoverAt"], lo, hi):
        if thread_ok(x["thread"]):
            moves[x["move"]] = moves.get(x["move"], 0) + 1
    typed = clicked = 0
    for x in _slice(ix["answers"], ix["answerAt"], lo, hi):
        if thread_ok(x["thread"]):
            if x["via"] == "typed":
                typed += 1
            else:
                clicked += 1
    return {
        "answersClicked": clicked, "answersTyped": typed, "typedShare": _r(typed / (typed + clicked)) if typed + clicked else None,
        "failovers": sum(moves.values()), "failoversBy": moves,
        "threads": n, "threadsPerDay": _r(n / days), "finished": len(fin), "finishedPerDay": _r(len(fin) / days),
        "decisions": len(ev), "decisionsBy": why, "decisionsPerThread": _r(len(ev) / n) if n else None,
        "runs": len(rs), "workRuns": len(work), "runsPerThread": _r(len(work) / n, 1) if n else None,
        "turnsPerThread": _r(sum(turns) / len(turn_threads), 1) if turn_threads else None,
        "spend": _r(spend), "spendPerDay": _r(spend / days), "spendByKind": {k: _r(v) for k, v in kinds.items()},
        "workSpend": _r(work_spend), "spendPerThread": _r(work_spend / n) if n else None,
        "spendPerFinished": _r(work_spend / len(fin)) if fin else None,
        "reviews": len(rv), "reviewClasses": cls, "reviewsPassed": passed,
        "reviewsPerThread": _r(len(rv) / n) if n else None,
        "reviewCost": _r(rcost), "reviewCostPerDay": _r(rcost / days),
        "reviewCostPerCatch": _r(rcost / cls["caught"]) if cls["caught"] else None,
        "reviewsEstimated": sum(1 for x in rv if x["estimated"]),
        "reviewsPassedShare": _r(passed / len(rv)) if rv else None,
        "reviewsNothingShare": _r(cls["nothing"] / len(rv)) if rv else None,
        "reviewsMustFixShare": _r((cls["caught"] + cls["mustFixNoFix"]) / len(rv)) if rv else None,
        "reviewsSignificantShare": _r(cls["caught"] / len(rv)) if rv else None,
        "noCost": sum(1 for r in rs if "spend" not in r),
    }


def breakdown(facts: dict[str, Any], lo: float, hi: float, flt: dict[str, list[str]], by: str) -> list[dict[str, Any]]:
    """Runs, work threads and dollars of the period per value of one dimension, the runs the filters keep."""
    ix = _index(facts)
    f = {d: set(v) for d, v in flt.items() if v}
    rows: dict[str, dict[str, Any]] = {}
    for r in _slice(ix["runs"], ix["runAt"], lo, hi):
        if not all(usage._value(r, d) in vals for d, vals in f.items()):
            continue
        row = rows.setdefault(usage._value(r, by), {"value": usage._value(r, by), "runs": 0, "threads": set(),
                                                    "workThreads": set(), "spend": 0.0, "noCost": 0})
        row["runs"] += 1
        row["threads"].add(str(r.get("thread")))
        if r.get("kind") == "work":
            row["workThreads"].add(str(r.get("thread")))
        row["spend"] += float(r.get("spend") or 0)
        row["noCost"] += 0 if "spend" in r else 1
    out = []
    for row in sorted(rows.values(), key=lambda x: (-x["spend"], -x["runs"], x["value"])):
        out.append({"value": row["value"], "runs": row["runs"], "threads": len(row["threads"]),
                    "workThreads": len(row["workThreads"]), "spend": _r(row["spend"]),
                    "spendPerThread": _r(row["spend"] / len(row["workThreads"])) if row["workThreads"] else None,
                    "noCost": row["noCost"]})
    return out


def options(facts: dict[str, Any], lo: float, hi: float) -> dict[str, list[dict[str, Any]]]:
    """The values each filter can take in the period, with how many runs have each (the filters' own choices not applied,
    so a filter can be changed to another value)."""
    ix = _index(facts)
    counts: dict[str, dict[str, int]] = {d: {} for d in DIMS}
    for r in _slice(ix["runs"], ix["runAt"], lo, hi):
        for d in DIMS:
            v = usage._value(r, d)
            counts[d][v] = counts[d].get(v, 0) + 1
    return {d: [{"value": v, "runs": c} for v, c in sorted(cs.items(), key=lambda x: (-x[1], x[0]))] for d, cs in counts.items()}


# ---- the baseline ---------------------------------------------------------------------------------------------------

# every number a card or the comparison table may set against a baseline's, and which way is better
BASELINE_KEYS = {"finishedPerDay": 1, "decisionsPerThread": -1, "spendPerFinished": -1, "spendPerDay": -1,
                 "spendPerThread": -1, "threadsPerDay": 1, "runsPerThread": -1, "turnsPerThread": -1,
                 "reviewsPerThread": -1, "reviewCostPerDay": -1, "reviewsPassedShare": 1, "reviewsNothingShare": -1,
                 "reviewsMustFixShare": -1, "reviewsSignificantShare": -1}


def baseline(bid: str, now_numbers: dict[str, Any], filtered: bool, b: dict[str, Any]) -> dict[str, Any]:
    """The recorded baseline's (b, from the facts) numbers next to the period's: {id, name, from, to, byHand, values,
    rows, filtered}."""
    base = b["metrics"] if isinstance(b.get("metrics"), dict) else periods.legacy(b)
    total = base.get("total") or {}
    rows = []
    for k, good in BASELINE_KEYS.items():
        a, x = now_numbers.get(k), total.get(k)
        if x is None:
            continue
        ch = round((a - x) / abs(x), 3) if isinstance(a, (int, float)) and isinstance(x, (int, float)) and x else None
        verdict = None
        if ch is not None and abs(ch) >= 0.05:
            verdict = "better" if ch * good > 0 else "worse"
        rows.append({"metric": k, "now": a, "baseline": x, "change": ch, "verdict": verdict})
    return {"id": bid, "name": str(b.get("name") or bid), "recorded": b.get("recorded"), "from": base.get("from"),
            "to": base.get("to"), "days": base.get("days"), "byHand": "metrics" not in b,
            "note": LEGACY_NOTE if "metrics" not in b else "", "filtered": filtered, "values": total, "rows": rows}


# ---- the response -----------------------------------------------------------------------------------------------------

def overview(q: dict[str, list[str]], now: float | None = None, facts: dict[str, Any] | None = None) -> dict[str, Any]:
    """The page's data for one query, or {"building": true, ...} while the facts are not ready yet."""
    now = time.time() if now is None else now
    qy = query(q, now)
    if facts is None:
        facts = statscache.ensure(wait=1.5)
    if facts is None:
        return {"building": True, **statscache.progress()}
    flt, lo, hi = qy["filters"], qy["lo"], qy["hi"]
    total = numbers(facts, lo, hi, flt)
    in_period = work_threads(facts, lo, hi, flt)
    series = []
    for b in buckets(lo, hi, qy["bucket"]):
        series.append({**b, **numbers(facts, max(b["lo"], lo), min(b["hi"], hi), flt, since=lo, of=in_period)})
    span = hi - lo
    prev = numbers(facts, lo - span, lo, flt) if _index(facts)["firstRun"] < lo else None
    out: dict[str, Any] = {
        "building": False, "asOf": facts["at"], "version": facts["version"], "tookMs": facts["tookMs"],
        "stale": statscache.stale(),
        "query": {"period": qy["period"], "from": lo, "to": hi, "days": round(qy["days"], 3), "bucket": qy["bucket"],
                  "filters": flt, "baseline": qy["baseline"], "by": qy["by"]},
        "totals": total, "previous": prev, "series": series, "options": options(facts, lo, hi),
        "breakdown": breakdown(facts, lo, hi, flt, qy["by"]),
        "baselines": [periods.summary(bid, b) for bid, b in facts["baselines"].items()],
        "runsInLedger": len(facts["runList"]),
    }
    if qy["baseline"]:
        if qy["baseline"] in facts["baselines"]:
            out["baseline"] = baseline(qy["baseline"], total, bool(flt), facts["baselines"][qy["baseline"]])
        else:
            out["baseline"] = None
            out["baselineMissing"] = qy["baseline"]
    return out


def handle(path: str, q: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    """The routes under /api/stats that the page reads: (status, body)."""
    try:
        if path == "/api/stats/overview":
            return 200, overview(q)
        if path == "/api/stats/baselines":
            facts = statscache.ensure(wait=1.5)
            return 200, {"baselines": [periods.summary(bid, b) for bid, b in (facts or {"baselines": {}})["baselines"].items()]}
    except ValueError as e:
        return 400, {"error": str(e)}
    return 404, {"error": "no such stats route"}
