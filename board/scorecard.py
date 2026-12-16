"""Build the two rolling scorecards once for each immutable snapshot."""

from collections import Counter

from . import cycle, measurements as m, periods, statsview, tokenstats
from .measurements import Row


def reviews(facts: Row, lo: float, hi: float, work: set[str], filters: dict[str, list[str]]) -> dict[str, Row]:
    requested = {}
    results: dict = {}
    fixed = set()
    rework = set()
    starts: dict = {}
    for run in facts["runList"]:
        if run.get("kind") == "review":
            starts.setdefault(run.get("thread"), run["at"])
    for d in sorted(facts["decisions"], key=periods._at):
        k, at, tid, rid = d.get("decision"), periods._at(d), d.get("thread"), d.get("from")
        if at >= hi:
            continue
        if k == "review-thread":
            requested[d.get("child")] = at
        if k == "review-fixed":
            fixed.add(rid)
        if k == "review-result" and rid and not d.get("failed") and type(d.get("must_count")) is int:
            results.setdefault((rid, d.get("headSha")), d)
        if k == "review-findings" and d.get("reopens") and lo <= at:
            rework.add(tid)
    reviewers = statsview.review_threads(facts, lo, hi, filters) if filters else None
    all_results = [d for d in results.values() if periods._at(d) >= lo]
    selected = [d for d in all_results if reviewers is None or d["from"] in reviewers]
    found = [d for d in selected if d["must_count"] > 0]
    rework.update(d["thread"] for d in all_results if d.get("thread") and d["must_count"] > 0)
    out = {
        "reviewMustFixCatchRate": m.rate(
            lo, hi, "Board verdicts", len(found), len(selected), verifiedFixed=sum(d["from"] in fixed for d in found)
        ),
        "reworkShare": m.rate(lo, hi, "active work", len(rework & work), len(work)),
    }
    for key, source in (("reviewTurnaroundMs", requested), ("reviewExecutionMs", starts)):
        values = [1000 * (periods._at(d) - source[d["from"]]) for d in selected if source.get(d["from"], hi) <= periods._at(d)]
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
    metrics = m.audit(rows, lo, hi)
    metrics.update(m.delivery(rows, lo, hi, facts["at"]))
    metrics.update(reviews(facts, lo, hi, work, filters))
    decisions = sum(1 for e in facts["stats"]["events"] if lo <= e["at"] < hi and e["thread"] in work)
    metrics["decisionsPerThread"] = m.rate(lo, hi, "active work", decisions, len(work), unit="/thread")
    via = Counter(e["via"] for e in facts["stats"]["answers"] if lo <= e["at"] < hi and (not filters or e["thread"] in work))
    generations = Counter(r.get("gen") or "unknown" for r in runs if lo <= r["at"] < hi)
    scope = sorted(generations)
    clocks = cycle.clocks([e for e in history if not e["reopened"]], rows, lo, hi)
    reopened = cycle.clocks([e for e in history if e["reopened"]], [], lo, hi)
    metrics.update(clocks["metrics"])
    for key in ("githubReviewMs", "githubReviewExecutionMs"):
        values = [r["value"] for r in rows if r["metric"] == key and lo <= r["at"] < hi and m.number(r.get("value"))]
        metrics[key] = m.metric(lo, hi, "ms", "GitHub reviews", len(values), m.percentile(values, 0.5), p90=m.percentile(values, 0.9))
    for value in [*metrics.values(), *reopened["metrics"].values()]:
        value.update(generationScope=scope)
    return {
        "schema": 2,
        "from": lo,
        "to": hi,
        "metrics": metrics,
        "via": dict(via),
        "quota": cycle.quota(facts["quality"], lo, hi),
        "seconds": clocks["seconds"],
        "reopened": reopened,
        "generations": [{"gen": k, "runs": n, "details": facts["gens"].get(k)} for k, n in generations.items()],
        "signature": [2, round(hi - lo), filters, scope, "initial"],
    }


def pair(facts: Row, days: int, filters: dict[str, list[str]] | None = None) -> dict[str, Row]:
    hi = facts["at"]
    lo = hi - days * m.DAY
    return {"current": window(facts, lo, hi, filters), "previous": window(facts, lo - days * m.DAY, lo, filters)}


def prepare(facts: Row, threads: dict[str, Row], calls: list[Row], uses: list[Row]) -> None:
    facts["runTimes"] = [r["at"] for r in facts["runList"]]
    facts["history"] = cycle.episodes(facts["quality"], facts["runList"], threads)
    now = facts["at"]
    facts["wip"] = cycle.snapshot(facts["history"], now)
    facts["calibration"] = cycle.backtest(facts["history"], now)
    facts["tokens"] = [
        dict(key=k, label=label, since=now - span, **tokenstats.window(facts["runs"], calls, uses, now - span, now))
        for k, label, span in tokenstats.WINDOWS
    ]
    facts["cards"] = {d: pair(facts, d) for d in (1, 7)}


def report(facts: Row, days: int, filters: dict[str, list[str]], baseline: str) -> Row:
    selected = {k: v for k, v in filters.items() if v}
    data = pair(facts, days, selected) if selected else facts["cards"][days]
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
        wip=facts["wip"],
        quota=data["current"]["quota"],
        calibration=facts["calibration"],
        dropped=m.lost,
        baselines=[dict(id=k, name=str(v.get("name") or k)) for k, v in facts["baselines"].items()],
    )
