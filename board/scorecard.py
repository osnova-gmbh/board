"""Build the two rolling scorecards once for each immutable snapshot."""

import datetime
from bisect import bisect_left
from collections import Counter
from typing import Any

from . import cycle, measurements as m, periods, stats, statsview, tokenstats, usage
from .measurements import Row


def _sig(facts: Row, name: str) -> tuple[int, int]:
    """Which list of the facts a memo was made from, and how long it was (a caller that appends to it gets a new one)."""
    value = facts.get(name) or ()
    return id(value), len(value)


def _memo(facts: Row, key: Any, build: Any) -> Any:
    """What every window of one snapshot reads the same way, worked out once per snapshot (the facts never change)."""
    cache = facts.setdefault("_memo", {})
    if key not in cache:
        cache[key] = build()
    return cache[key]


def _decisions_of(facts: Row, *kinds: str) -> list[Row]:
    """The decision lines of these kinds, in the log's order."""
    return _memo(facts, ("decisions", kinds, _sig(facts, "decisions")), lambda: [d for d in facts.get("decisions") or [] if d.get("decision") in kinds])


def _timed(facts: Row, key: str) -> tuple[list[float], list[Row]]:
    """A list of decision lines sorted by time, with their times, for reading one window by bisection."""
    def build() -> tuple[list[float], list[Row]]:
        pairs = sorted(((periods._at(d), i, d) for i, d in enumerate(facts.get(key) or [])), key=lambda x: (x[0], x[1]))
        return [a for a, _, _ in pairs], [d for _, _, d in pairs]
    return _memo(facts, ("timed", key, _sig(facts, key)), build)


def _between(facts: Row, key: str, lo: float, hi: float) -> list[Row]:
    times, lines = _timed(facts, key)
    return lines[bisect_left(times, lo):bisect_left(times, hi)]


def reviews(facts: Row, lo: float, hi: float, work: set[str], filters: dict[str, list[str]]) -> dict[str, Row]:
    requested = {}
    fixed: dict[str, float] = {}
    rework = set()
    starts: dict = {}
    for run in facts["runList"]:
        if run.get("kind") == "review":
            starts.setdefault(run.get("thread"), []).append(run["at"])
    times, lines = _memo(facts, ("reviewLines", _sig(facts, "decisions")), lambda: (
        lambda pairs: ([a for a, _ in pairs], [d for _, d in pairs]))(
        sorted(((periods._at(d), d) for d in _decisions_of(facts, "review-thread", "review-fixed", "review-findings")),
               key=lambda x: x[0])))
    for at, d in zip(times[:bisect_left(times, hi)], lines, strict=False):
        k, tid, rid = d.get("decision"), d.get("thread"), d.get("from")
        if k == "review-thread":
            requested[d.get("child")] = at
        if k == "review-fixed" and rid:
            fixed[rid] = at
        if k == "review-findings" and d.get("reopens") and lo <= at:
            rework.add(tid)
    reviewers = statsview.review_threads(facts, lo, hi, filters) if filters else None
    results, conflicts = stats.review_results(_decisions_of(facts, "review-result"), lo, hi)
    all_results = [d for d in results if not d.get("failed") and type(d.get("must_count")) is int]
    selected = [d for d in all_results if reviewers is None or d["from"] in reviewers]
    found = [d for d in selected if d["must_count"] > 0]
    rework.update(d["thread"] for d in all_results if d.get("thread") and d["must_count"] > 0)
    out = {
        "reviewMustFixCatchRate": m.rate(
            lo, hi, "Board verdicts", len(found), len(selected),
            verifiedFixed=sum(fixed.get(d["from"], 0) >= periods._at(d) for d in found), conflicts=conflicts,
            failed=sum(bool(d.get("failed")) and (reviewers is None or d["from"] in reviewers) for d in results),
        ),
        "reworkShare": m.rate(lo, hi, "active work", len(rework & work), len(work)),
    }
    for key in ("reviewTurnaroundMs", "reviewExecutionMs"):
        values = []
        for d in selected:
            at = periods._at(d)
            start = requested.get(d["from"]) if key == "reviewTurnaroundMs" else max(
                (t for t in starts.get(d["from"], []) if t <= at), default=None)
            if start is not None and start <= at:
                values.append(1000 * (at - start))
        out[key] = m.metric(
            lo,
            hi,
            "ms",
            "Board reviews",
            len(values),
            m.percentile(values, 0.5),
            p90=m.percentile(values, 0.9),
            missing=len(selected) - len(values),
        )
    return out


def _power_of_swarm(facts: Row, rows: list[Row], lo: float, hi: float, work: set[str], filters: dict[str, list[str]],
                    by_metric: dict[str, list[Row]] | None = None) -> Row:
    """Power of the Swarm: complexity-weighted merged PRs + non-PR completed work threads per day (no double-count).
    by_metric: the rows grouped by metric (measurements.group_by_metric), when the caller has them."""
    index = by_metric if by_metric is not None else m.group_by_metric(rows)
    days = max((hi - lo) / m.DAY, 1e-9)
    sizes = facts.get("stats", {}).get("sizes") or {}
    thread_kind = {str(r.get("thread")): str(r.get("kind") or "work") for r in facts.get("runList") or [] if r.get("thread")}

    def is_work_tid(tid: str) -> bool:
        if not tid or tid == "ORCH":
            return False
        return thread_kind.get(tid, "work") not in ("review", "probe", "orchestrator")

    def allowed_tid(tid: str) -> bool:
        return (not filters) or (tid in work)

    def size_info(tid: str) -> tuple[int, bool]:
        entry = sizes.get(tid)
        if isinstance(entry, tuple) and len(entry) == 2 and entry[0] in stats.SIZE_SCORE:
            return stats.SIZE_SCORE[entry[0]], bool(entry[1])
        return 1, True

    # 1. Completed work threads in [lo, hi): thread-accepted-done (quality.jsonl) U decision=="complete" (decisions.jsonl)
    completed: set[str] = set()
    for r in index.get("thread-accepted-done") or ():
        if lo <= r["at"] < hi:
            tid = str(r.get("thread") or "")
            if is_work_tid(tid) and allowed_tid(tid):
                completed.add(tid)
    for d in _decisions_of(facts, "complete"):
        at = periods._at(d)
        if lo <= at < hi:
            tid = str(d.get("thread") or "")
            if is_work_tid(tid) and allowed_tid(tid):
                completed.add(tid)

    # 2. Canonical merged PRs in [lo, hi): quality merge U cloud-merge U trunk-pr-merged; heuristic fallback if zero canonical
    merged_prs: dict[str, str] = {}
    for r in index.get("merge") or ():
        if r.get("repo") and type(r.get("pr")) is int and lo <= r["at"] < hi:
            tid = str(r.get("thread") or "")
            if not filters or tid in work:
                merged_prs[f"{str(r['repo']).lower()}#{r['pr']}"] = tid
    for d in _decisions_of(facts, "cloud-merge", "trunk-pr-merged"):
        at = periods._at(d)
        if d.get("repo") and type(d.get("pr")) is int and lo <= at < hi:
            tid = str(d.get("thread") or "")
            if not filters or tid in work:
                merged_prs.setdefault(f"{str(d['repo']).lower()}#{d['pr']}", tid)
    pr_source = "canonical"
    if not merged_prs:
        for p in facts.get("stats", {}).get("prs") or []:
            mat = p.get("merged")
            tid = str(p.get("thread") or "")
            if mat and lo <= mat < hi and (not filters or tid in work):
                merged_prs[str(p["pr"])] = tid
        if merged_prs:
            pr_source = "heuristic"

    pr_owner_threads = {tid for tid in merged_prs.values() if tid}
    no_pr_completed = completed - pr_owner_threads
    weighted_prs = 0
    unweighted_prs = 0
    triaged_count = 0
    estimated_count = 0
    weights_used: list[int] = []
    for tid in merged_prs.values():
        if tid:
            w, est = size_info(tid)
            weighted_prs += w
            weights_used.append(w)
            triaged_count += int(not est)
            estimated_count += int(est)
        else:
            weighted_prs += 1
            unweighted_prs += 1
            weights_used.append(1)
            estimated_count += 1
    weighted_no_pr = 0
    for tid in no_pr_completed:
        w, est = size_info(tid)
        weighted_no_pr += w
        weights_used.append(w)
        triaged_count += int(not est)
        estimated_count += int(est)
    weighted_comp_total = sum(size_info(tid)[0] for tid in completed)
    swarm_points = weighted_prs + weighted_no_pr
    deliverables = len(merged_prs) + len(no_pr_completed)
    has_activity = bool(work or deliverables)
    val = round(swarm_points / days, 2) if has_activity else None
    mean_c = round(sum(weights_used) / len(weights_used), 2) if weights_used else None
    triaged_share = round(triaged_count / len(weights_used), 3) if weights_used else None
    return m.metric(
        lo,
        hi,
        "pts/day",
        "Swarm delivery",
        deliverables,
        val,
        numerator=swarm_points,
        denominator=round(days, 2),
        missing=unweighted_prs,
        swarmPoints=swarm_points,
        days=round(days, 2),
        components={
            "mergedPRs": len(merged_prs),
            "weightedMergedPRs": weighted_prs,
            "completedThreadsTotal": len(completed),
            "completedThreadsWithoutPR": len(no_pr_completed),
            "weightedCompletedThreadsWithoutPR": weighted_no_pr,
            "weightedCompletedThreadsTotal": weighted_comp_total,
            "activeWorkThreads": len(work),
        },
        complexity={
            "mean": mean_c,
            "triagedCount": triaged_count,
            "estimatedCount": estimated_count,
            "triagedShare": triaged_share,
        },
        prSource=pr_source,
    )


# Who decides, and the share each should have (percent of all decisions). The orchestrator's target is a range.
TARGETS = {"engine": (80.0, 80.0), "orchestrator": (10.0, 15.0), "supervisor": (4.5, 4.5), "owner": (0.5, 0.5)}


def _deciders(facts: Row, lo: float, hi: float, owner: int, work: set[str], filters: dict[str, list[str]]) -> Row:
    """Recorded engine and orchestrator decisions, supervisor actions and observed owner responses."""
    def keep(tid: Any) -> bool:
        return not filters or str(tid or "") in work

    engine = supervisor = 0
    inside = _between(facts, "splitLines", lo, hi)
    for d in inside:
        if not keep(d.get("thread")):
            continue
        if d.get("source") == "engine":
            engine += 1
        elif str(d.get("source") or d.get("by") or "").startswith("supervisor:") and d.get("decision") != "relayed":
            supervisor += 1       # a relayed call is the same act as the message or hold it made
    supervisor += sum(1 for x in facts.get("stats", {}).get("supervisorMessages") or [] if lo <= x["at"] < hi and keep(x["thread"]))
    orchestrator = sum(1 for d in inside if d.get("source") == "orchestrator" and keep(d.get("thread")))
    counts = {"engine": engine, "orchestrator": orchestrator, "supervisor": supervisor, "owner": owner}
    total = sum(counts.values())
    shares = {k: (round(100 * v / total, 2) if total else None) for k, v in counts.items()}
    return m.metric(
        lo, hi, "%", "decision log", total, shares["owner"], numerator=owner, denominator=total,
        counts=counts, shares=shares, targets={k: list(v) for k, v in TARGETS.items()},
    )


def _refusals(facts: Row, lo: float, hi: float, work: set[str], filters: dict[str, list[str]]) -> Row:
    """Refused steps and starts per run start: the entries the log names refused, a denied step check, a start the queue gave up."""
    def keep(tid: Any) -> bool:
        return not filters or str(tid or "") in work

    refused = sum(
        1 for d in _between(facts, "splitLines", lo, hi)
        if keep(d.get("thread"))
        and (str(d.get("decision") or "").endswith("-refused") or d.get("decision") == "queue-gave-up"
             or (d.get("decision") == "step" and d.get("verdict") == "deny"))
    )
    starts = sum(1 for r in facts.get("runList") or [] if lo <= r["at"] < hi and keep(r.get("thread")))
    return m.rate(lo, hi, "decision log", refused, starts, unit="/start", refusals=refused, starts=starts)


def _card_wait(facts: Row, lo: float, hi: float, work: set[str], filters: dict[str, list[str]]) -> Row:
    """Minutes a card waited for the owner, from its asking to the owner's answer (or to the day the run gave up on it).
    A card without an end stamp is counted as missing; one still waiting is pending."""
    cards = [c for c in facts.get("stats", {}).get("cards") or [] if lo <= c["at"] < hi and (not filters or c["thread"] in work)]
    waits = [(c["end"] - c["at"]) / 60 for c in cards if c.get("end") and c["end"] >= c["at"]]
    pending = sum(1 for c in cards if c.get("waiting"))
    return m.metric(lo, hi, "min", "permission cards", len(waits), m.percentile(waits, 0.5),
                    missing=len(cards) - len(waits) - pending, p90=m.percentile(waits, 0.9),
                    pending=pending, cards=len(cards), totalMinutes=round(sum(waits), 1))


def window(facts: Row, lo: float, hi: float, filters: dict[str, list[str]] | None = None) -> Row:
    filters = {k: v for k, v in (filters or {}).items() if v}
    work = statsview.work_threads(facts, lo, hi, filters)
    rows = facts["quality"]
    history = facts["history"]
    runs = facts["runList"]
    if filters:
        # Thread evidence follows work in this window. Standalone reports must
        # supply the selected dimensions themselves (missing isn't a run).
        def included(row: Row) -> bool:
            if row.get("thread"):
                return row["thread"] in work
            return all(k in row for k in filters) and statsview.matches(row, filters)

        rows = [r for r in rows if included(r)]
        history = [e for e in history if e["thread"] in work]
        runs = statsview.matching(runs, filters)
    everything = _quality_index(facts)
    index = m.group_by_metric(rows) if filters else everything
    metrics = m.audit(rows, lo, hi, by_metric=index)
    cost_index = None if filters else _memo(facts, ("costIndex", _sig(facts, "quality")), lambda: m.build_cost_index(everything.get("allocation") or []))
    metrics.update(m.delivery(rows, lo, hi, facts["at"], by_metric=index, cost_index=cost_index))
    metrics.update(reviews(facts, lo, hi, work, filters))
    all_events = [e for e in facts["stats"]["events"] if lo <= e["at"] < hi and (not filters or e["thread"] in work)]
    work_events = [e for e in all_events if e["thread"] in work]
    orch_events = [e for e in all_events if e["thread"] == "ORCH"]
    stale_events = [e for e in all_events if e["thread"] not in work and e["thread"] != "ORCH"]
    decisions_by = {k: sum(1 for e in all_events if e.get("why") == k) for k in stats.REASONS}
    decisions_scope = {"work": len(work_events), "orch": len(orch_events), "stale": len(stale_events)}
    days = max((hi - lo) / m.DAY, 1e-9)
    agent_hours = sum(
        max(0.0, min(float(r.get("end") or r["at"]), hi) - r["at"])
        for r in runs if lo <= r["at"] < hi
    ) / 3600
    metrics["decisionsPerThread"] = m.rate(
        lo, hi, "active work", len(work_events), len(work), unit="/thread",
        decisionsBy={k: sum(1 for e in work_events if e.get("why") == k) for k in stats.REASONS},
        decisionsScope=decisions_scope,
    )
    metrics["decisionsPerDay"] = m.rate(
        lo, hi, "all user decisions", len(all_events), round(days, 2), unit="/day",
        decisionsBy=decisions_by,
        decisionsScope=decisions_scope,
        decisionsPerWorkHour=round(len(all_events) / agent_hours, 2) if agent_hours > 0.01 else None,
        agentHours=round(agent_hours, 1),
    )
    metrics["powerOfSwarm"] = _power_of_swarm(facts, rows, lo, hi, work, filters, by_metric=index)
    metrics["threadsPerDay"] = m.rate(lo, hi, "active work", len(work), round(days, 2), unit="/day")
    owner = sum(1 for a in facts["stats"].get("ownerActions", []) if lo <= a["at"] < hi and (not filters or a["thread"] in work))
    metrics["deciderSplit"] = _deciders(facts, lo, hi, owner, work, filters)
    metrics["refusalsPerStart"] = _refusals(facts, lo, hi, work, filters)
    metrics["cardWaitMinutes"] = _card_wait(facts, lo, hi, work, filters)
    via = Counter(e["via"] for e in facts["stats"]["answers"] if lo <= e["at"] < hi and (not filters or e["thread"] in work))
    generations = Counter(r.get("gen") or "unknown" for r in runs if lo <= r["at"] < hi)
    scope = sorted(generations)
    clocks = cycle.clocks([e for e in history if not e["reopened"]], rows, lo, hi, by_metric=index)
    reopened = cycle.clocks([e for e in history if e["reopened"]], [], lo, hi)
    metrics.update(clocks["metrics"])
    for key in ("githubReviewMs", "githubReviewExecutionMs"):
        values = [r["value"] for r in index.get(key) or () if lo <= r["at"] < hi and m.number(r.get("value"))]
        metrics[key] = m.metric(lo, hi, "ms", "GitHub reviews", len(values), m.percentile(values, 0.5), p90=m.percentile(values, 0.9))
    for value in [*metrics.values(), *reopened["metrics"].values()]:
        value.update(generationScope=scope)
    return {
        "schema": 2,
        "from": lo,
        "to": hi,
        "metrics": metrics,
        "via": dict(via),
        "quota": cycle.quota(facts["quality"], lo, hi, by_metric=everything),
        "seconds": clocks["seconds"],
        "reopened": reopened,
        "generations": [{"gen": k, "runs": n, "details": facts["gens"].get(k)} for k, n in generations.items()],
        "signature": [2, round(hi - lo), filters, scope, "initial"],
    }


def _quality_index(facts: Row) -> dict[str, list[Row]]:
    """The snapshot's measurements by metric: built with the snapshot (statscache), else once here."""
    index = facts.get("qualityByMetric")
    if index is None:
        index = facts["qualityByMetric"] = m.group_by_metric(facts["quality"])
    return index


# The decisions-per-thread trend: (bucket seconds, how many buckets) for each view. The week view shows the week before
# too, so a fall (or a rise) across days is in sight; the day view the last 24 hours in two-hour steps.
TREND_BUCKETS = {7: (m.DAY, 14), 1: (2 * 3600, 12)}


_EPOCH_UTC = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)


def _trend_label(at: float, step: float) -> str:
    when = _EPOCH_UTC + datetime.timedelta(seconds=at)
    if step >= m.DAY:
        return f"{when.strftime('%b')} {when.day}"
    return when.strftime("%H:%M")


def decisions_trend(facts: Row, days: int, filters: dict[str, list[str]] | None = None) -> Row:
    """Decisions per thread over time, by the KPI's own definition: the owner-facing decisions on active work threads
    of a span over the distinct active work threads of that span (statsview.work_threads), with the same filters.
    current/previous are the KPI's own two windows; each point is one bucket of the period (UTC), ending now."""
    filters = {k: v for k, v in (filters or {}).items() if v}
    hi = facts["at"]
    step, count = TREND_BUCKETS.get(days, TREND_BUCKETS[7])
    events = facts.get("stats", {}).get("events") or []
    order = facts.get("_trendEvents")
    if order is None or order[0] is not events:
        stamps = sorted((e["at"], e["thread"]) for e in events if isinstance(e.get("at"), (int, float)))
        order = facts["_trendEvents"] = (events, [a for a, _ in stamps], [t for _, t in stamps])
    _, times, owners = order

    def span(lo: float, hi: float) -> tuple[int, int, int, float | None]:
        work = statsview.work_threads(facts, lo, hi, filters)
        inside = owners[bisect_left(times, lo):bisect_left(times, hi)]
        decided = sum(1 for t in inside if t in work)
        total = decided if filters else len(inside)      # every decision of the span, as the KPI's decisionsPerDay
        return decided, len(work), total, (decided / len(work) if work else None)

    points = []
    first = hi - step * count
    for i in range(count):
        lo, top = first + i * step, first + (i + 1) * step
        decided, threads, total, value = span(lo, top)
        points.append({"label": _trend_label(top - 1 if step >= m.DAY else lo, step), "from": lo, "to": top,
                       "decisions": decided, "threads": threads, "totalDecisions": total,
                       "decisionsPerThread": round(value, 4) if value is not None else None})
    period = days * m.DAY
    current = span(hi - period, hi)[3]
    previous = span(hi - 2 * period, hi - period)[3]
    delta = round(current - previous, 4) if current is not None and previous is not None else None
    direction = None if delta is None else "flat" if abs(delta) < 0.005 else "down" if delta < 0 else "up"
    return {
        "unit": "/thread", "periodDays": days, "bucketSeconds": step, "bucketCount": count, "from": first, "to": hi,
        "current": round(current, 4) if current is not None else None,
        "previous": round(previous, 4) if previous is not None else None,
        "delta": delta, "deltaPct": round(100 * delta / previous, 1) if delta is not None and previous else None,
        "direction": direction, "filters": filters, "points": points,
    }


def pair(facts: Row, days: int, filters: dict[str, list[str]] | None = None) -> dict[str, Row]:
    hi = facts["at"]
    lo = hi - days * m.DAY
    return {"current": window(facts, lo, hi, filters), "previous": window(facts, lo - days * m.DAY, lo, filters)}


def prepare(facts: Row, threads: dict[str, Row], calls: list[Row], uses: list[Row]) -> None:
    facts["runTimes"] = [r["at"] for r in facts["runList"]]
    _quality_index(facts)
    facts["history"] = cycle.episodes(facts["quality"], facts["runList"], threads)
    now = facts["at"]
    facts["wip"] = cycle.snapshot(facts["history"], now)
    facts["calibration"] = cycle.backtest(facts["history"], now)
    facts["calls"], facts["uses"] = calls, uses
    # each run's own share, worked out once for the snapshot: statscache resolves the timed runs; when every run is
    # timed (as every run the board records is) that is the same answer for all of them
    runs = facts["runs"]
    own = facts.get("ownRuns")
    if own is None or len(own) != len(runs) or any(rid not in own for rid in runs):
        own = usage.resolve_own_runs(runs)
    prepared = tokenstats.prepare_calls(calls, uses)
    facts["tokens"] = [
        dict(key=k, label=label, since=now - span,
             **tokenstats.window(runs, calls, uses, now - span, now, resolved=own, prepared=prepared))
        for k, label, span in tokenstats.WINDOWS
    ]
    facts["cards"] = {d: pair(facts, d) for d in (1, 7)}
    facts["trend"] = {d: decisions_trend(facts, d) for d in (1, 7)}


def report(facts: Row, days: int, filters: dict[str, list[str]], baseline: str) -> Row:
    selected = {k: v for k, v in filters.items() if v}
    data = pair(facts, days, selected) if selected else facts["cards"][days]
    trend = decisions_trend(facts, days, selected) if selected or days not in facts.get("trend", {}) else facts["trend"][days]
    ref = facts["baselines"].get(baseline, {}).get("scorecard") if baseline else data["previous"]
    # Paired windows share schema and selection by construction. Only saved
    # baselines require identical observed generations.
    comparable = not baseline or (isinstance(ref, dict) and ref.get("signature") == data["current"]["signature"])
    return dict(
        current=data["current"],
        reference=ref if comparable else None,
        comparable=comparable,
        asOf=facts["at"],
        tokens=facts["tokens"],
        tokensScope="global",
        wip=facts["wip"],
        quota=data["current"]["quota"],
        calibration=facts["calibration"],
        decisionsTrend=trend,
        dropped=m.lost,
        baselines=[dict(id=k, name=str(v.get("name") or k)) for k, v in facts["baselines"].items()],
    )
