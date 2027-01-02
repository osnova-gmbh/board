"""Build the two rolling scorecards once for each immutable snapshot."""

import datetime
from bisect import bisect_left
from itertools import accumulate, pairwise
from collections import Counter
from typing import Any

from . import config, cycle, measurements as m, periods, stats, statsview, tokenstats, usage
from .measurements import Row


def _memo(facts: Row, key: Any, build: Any, source: Any) -> Any:
    """What every window of one snapshot reads the same way, worked out once from `source` (a list of the facts). An
    entry counts only while it was made from that very list at that length: a caller that appends to the list, or a new
    snapshot that holds another list, gets a new one; a new snapshot that holds the same list keeps it (carry_memo)."""
    cache = facts.setdefault("_memo", {})
    entry = cache.get(key)
    if entry is None or entry[0] is not source or entry[1] != len(source):
        entry = cache[key] = (source, len(source), build())
    return entry[2]


def carry_memo(old: Row | None, new: Row) -> None:
    """Hand a new snapshot what the last one worked out from lists the new one still holds (unchanged inputs)."""
    if not old or not old.get("_memo"):
        return
    held: dict[int, Any] = {id(v): v for v in (*new.values(), *(new.get("stats") or {}).values()) if isinstance(v, list)}
    kept = {}
    for key, entry in old["_memo"].items():
        source = entry[0]
        if isinstance(source, list) and entry[1] == len(source) and held.get(id(source)) is source:
            kept[key] = entry
    new["_memo"] = kept


def _decisions_of(facts: Row, *kinds: str) -> list[Row]:
    """The decision lines of these kinds, in the log's order."""
    lines = facts.get("decisions") or []
    return _memo(facts, ("decisions", kinds), lambda: [d for d in lines if d.get("decision") in kinds], lines)


def _timed(facts: Row, key: str) -> tuple[list[float], list[Row]]:
    """A list of decision lines sorted by time, with their times, for reading one window by bisection."""
    lines = facts.get(key) or []

    def build() -> tuple[list[float], list[Row]]:
        stamps = [periods._at(d) for d in lines]
        order = sorted(range(len(lines)), key=stamps.__getitem__)          # stable: equal times keep the log's order
        return [stamps[i] for i in order], [lines[i] for i in order]
    return _memo(facts, ("timed", key), build, lines)


def _in_time_order(facts: Row, key: str) -> bool:
    """Whether a list of the facts is in time order (the snapshot keeps its runs and measurements so)."""
    rows = facts.get(key) or []
    return _memo(facts, ("ordered", key), lambda: all(a["at"] <= b["at"] for a, b in pairwise(rows)), rows)


def _stat_window(facts: Row, key: str, lo: float, hi: float) -> list[Row]:
    """The items of facts["stats"][key] (events, answers, owner actions) in [lo, hi), from one time-ordered copy."""
    items = facts.get("stats", {}).get(key) or []

    def build() -> tuple[list[float], list[Row]]:
        timed = [e for e in items if isinstance(e.get("at"), (int, float))]
        stamps = [e["at"] for e in timed]
        order = sorted(range(len(timed)), key=stamps.__getitem__)
        return [stamps[i] for i in order], [timed[i] for i in order]
    times, rows = _memo(facts, ("stat", key), build, items)
    return rows[bisect_left(times, lo):bisect_left(times, hi)]


def _split_kind(d: Row) -> tuple[bool, bool, bool, bool]:
    """(an engine decision, a supervisor's act, an orchestrator decision, a refusal) for one split line."""
    source = d.get("source")
    decision = d.get("decision")
    supervisor = source != "engine" and str(source or d.get("by") or "").startswith("supervisor:") and decision != "relayed"
    refused = (str(decision or "").endswith("-refused") or decision == "queue-gave-up"
               or (decision == "step" and d.get("verdict") == "deny"))
    return source == "engine", supervisor, source == "orchestrator", refused


def _split_totals(facts: Row) -> list[list[int]]:
    """Running totals of each kind over the split lines in time order: an unfiltered window is two look-ups."""
    def build() -> list[list[int]]:
        kinds = [_split_kind(d) for d in _timed(facts, "splitLines")[1]]
        return [list(accumulate((k[i] for k in kinds), initial=0)) for i in range(4)]
    return _memo(facts, ("splitTotals",), build, facts.get("splitLines") or [])


def _split_counts(facts: Row, lo: float, hi: float, keep: Any, filters: dict[str, list[str]]) -> list[int]:
    """How many split lines of [lo, hi) are (engine, supervisor, orchestrator, refused), kept threads only."""
    times, lines = _timed(facts, "splitLines")
    a, b = bisect_left(times, lo), bisect_left(times, hi)
    if not filters:
        return [column[b] - column[a] for column in _split_totals(facts)]
    counts = [0, 0, 0, 0]
    for d in lines[a:b]:
        if keep(d.get("thread")):
            for i, hit in enumerate(_split_kind(d)):
                counts[i] += hit
    return counts


def reviews(facts: Row, lo: float, hi: float, work: set[str], filters: dict[str, list[str]]) -> dict[str, Row]:
    requested = {}
    fixed: dict[str, float] = {}
    rework = set()
    starts: dict = {}
    for run in facts["runList"]:
        if run.get("kind") == "review":
            starts.setdefault(run.get("thread"), []).append(run["at"])
    times, lines = _memo(facts, ("reviewLines",), lambda: (
        lambda pairs: ([a for a, _ in pairs], [d for _, d in pairs]))(
        sorted(((periods._at(d), d) for d in _decisions_of(facts, "review-thread", "review-fixed", "review-findings")),
               key=lambda x: x[0])), facts.get("decisions") or [])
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
    run_list = facts.get("runList") or []
    thread_kind = _memo(facts, ("threadKind",), lambda: {
        str(r.get("thread")): str(r.get("kind") or "work") for r in run_list if r.get("thread")}, run_list)

    def is_work_tid(tid: str) -> bool:
        if not tid or tid in config.ORCH_LIKE:
            return False
        return thread_kind.get(tid, "work") not in ("review", "probe", "orchestrator")

    def allowed_tid(tid: str) -> bool:
        return (not filters) or (tid in work)

    def size_info(tid: str) -> tuple[int, bool]:
        entry = sizes.get(tid)
        if isinstance(entry, (tuple, list)) and len(entry) == 2 and entry[0] in stats.SIZE_SCORE:   # a list once it went through JSON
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
    # a thread whose pull request merged at any time is delivered by that merge: its completion before or after the
    # window must not score it a second time (a merge in another window used to leave the completion counting again)
    ever_merged = {str(r.get("thread") or "") for r in index.get("merge") or () if r.get("repo") and type(r.get("pr")) is int}
    ever_merged |= {str(d.get("thread") or "") for d in _decisions_of(facts, "cloud-merge", "trunk-pr-merged")
                    if d.get("repo") and type(d.get("pr")) is int}
    no_pr_completed = completed - pr_owner_threads - ever_merged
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

    # a relayed call is the same act as the message or hold it made: not a supervisor's act of its own
    engine, supervisor, orchestrator, _ = _split_counts(facts, lo, hi, keep, filters)
    supervisor += sum(1 for x in facts.get("stats", {}).get("supervisorMessages") or [] if lo <= x["at"] < hi and keep(x["thread"]))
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

    refused = _split_counts(facts, lo, hi, keep, filters)[3]
    if filters or "runTimes" not in facts:
        starts = sum(1 for r in facts.get("runList") or [] if lo <= r["at"] < hi and keep(r.get("thread")))
    else:
        starts = bisect_left(facts["runTimes"], hi) - bisect_left(facts["runTimes"], lo)
    return m.rate(lo, hi, "decision log", refused, starts, unit="/start", refusals=refused, starts=starts)


def _card_wait(facts: Row, lo: float, hi: float, work: set[str], filters: dict[str, list[str]]) -> Row:
    """Minutes a card waited for the owner, from its asking to the owner's answer (or to the day the run gave up on it).
    A card without an end stamp is counted as missing; one still waiting is pending."""
    cards = [c for c in facts.get("stats", {}).get("cards") or [] if lo <= c["at"] < hi and (not filters or c["thread"] in work)]
    measured = [c for c in cards if c.get("end") and c["end"] >= c["at"]]     # an end before the start (clock skew) is not a wait
    waits = [(c["end"] - c["at"]) / 60 for c in measured]
    done = {id(c) for c in measured}
    pending = sum(1 for c in cards if c.get("waiting") and id(c) not in done)    # a card counts once: waited, pending or missing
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
    ordered = _in_time_order(facts, "quality")              # a filter keeps the order
    metrics = m.audit(rows, lo, hi, by_metric=index, ordered=ordered)
    cost_index = None if filters else _memo(facts, ("costIndex",), lambda: m.build_cost_index(everything.get("allocation") or []), facts["quality"])
    metrics.update(m.delivery(rows, lo, hi, facts["at"], by_metric=index, cost_index=cost_index))
    metrics.update(reviews(facts, lo, hi, work, filters))
    all_events = [e for e in _stat_window(facts, "events", lo, hi) if not filters or e["thread"] in work]
    work_events = [e for e in all_events if e["thread"] in work]
    orch_events = [e for e in all_events if e["thread"] == "ORCH"]
    stale_events = [e for e in all_events if e["thread"] not in work and e["thread"] != "ORCH"]
    decisions_by = {k: sum(1 for e in all_events if e.get("why") == k) for k in stats.REASONS}
    decisions_scope = {"work": len(work_events), "orch": len(orch_events), "stale": len(stale_events)}
    # the formula behind "Decisions reaching you": what the owner did + what still waits for them; automated events
    # (completions, engine parks, failed runs, orchestrator handling) are listed beside it and never added
    inside_ok = (lambda e: not filters or e["thread"] in work)
    surfaced = [e for e in _stat_window(facts, "escalations", lo, hi) if inside_ok(e)]
    automated = [e for e in _stat_window(facts, "automatedEvents", lo, hi) if inside_ok(e)]
    owner_clicks = decisions_by.get("owner", 0)
    open_escalations = decisions_by.get("escalation", 0)
    days = max((hi - lo) / m.DAY, 1e-9)
    formula: dict[str, Any] = {
        "decisionsBySource": stats.decision_sources(all_events, days, len(work)),
        "ownerActions": owner_clicks, "openEscalations": open_escalations, "escalationsToOwner": len(surfaced),
        "automatedEvents": len(automated),
        "automatedBy": {k: sum(1 for e in automated if e.get("why") == k) for k in stats.AUTOMATED},
        "formula": "owner clicks/answers + open escalations awaiting you; automated completions/parks excluded",
    }
    inside = m.window_of(runs, lo, hi, _in_time_order(facts, "runList"))
    agent_hours = sum(max(0.0, min(float(r.get("end") or r["at"]), hi) - r["at"]) for r in inside) / 3600
    metrics["decisionsPerThread"] = m.rate(
        lo, hi, "active work", len(all_events), len(work), unit="/thread",
        decisionsBy={k: sum(1 for e in all_events if e.get("why") == k) for k in stats.REASONS},
        decisionsScope=decisions_scope, **formula,
    )
    metrics["decisionsPerDay"] = m.rate(
        lo, hi, "owner actions + open escalations", len(all_events), round(days, 2), unit="/day",
        decisionsBy=decisions_by,
        decisionsScope=decisions_scope, **formula,
        decisionsPerWorkHour=round(len(all_events) / agent_hours, 2) if agent_hours > 0.01 else None,
        agentHours=round(agent_hours, 1),
    )
    metrics["powerOfSwarm"] = _power_of_swarm(facts, rows, lo, hi, work, filters, by_metric=index)
    metrics["threadsPerDay"] = m.rate(lo, hi, "active work", len(work), round(days, 2), unit="/day")
    owner = sum(1 for a in _stat_window(facts, "ownerActions", lo, hi) if not filters or a["thread"] in work)
    metrics["deciderSplit"] = _deciders(facts, lo, hi, owner, work, filters)
    metrics["refusalsPerStart"] = _refusals(facts, lo, hi, work, filters)
    metrics["cardWaitMinutes"] = _card_wait(facts, lo, hi, work, filters)
    via = Counter(e["via"] for e in _stat_window(facts, "answers", lo, hi) if not filters or e["thread"] in work)
    generations = Counter(r.get("gen") or "unknown" for r in inside)
    scope = sorted(generations)
    clocks = cycle.clocks([e for e in history if not e["reopened"]], rows, lo, hi, by_metric=index)
    reopened = cycle.clocks([e for e in history if e["reopened"]], [], lo, hi)
    metrics.update(clocks["metrics"])
    for key in ("githubReviewMs", "githubReviewExecutionMs"):
        values = [r["value"] for r in m.window_of(index.get(key) or [], lo, hi, ordered) if m.number(r.get("value"))]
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
    """Decisions per thread over time, by the KPI's own definition: the owner-facing decisions across all threads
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
        return total, len(work), total, (total / len(work) if work else None)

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
