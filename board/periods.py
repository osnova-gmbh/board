"""Comparing periods: the stats of any span of time, by model and effort, and against a recorded baseline.

A period is [from, to). Its numbers, each overall and per model and effort:
- spend: what the runs cost at API list prices (usage.TokenCount: model_usage_since_last_result, else the last
  running total of a log), all runs and by kind (work, review, orchestrator, probe), plus the decision engine's own
  calls (their cost_usd in the decision log: "engine"); workSpend is the work runs' and the engine's on work threads;
- threads: work threads with a run in the period; finished: those whose goal was reached in it (the decision
  engine's "complete"), and per day;
- user decisions per thread (board/stats.py's decisions that reached the user), runs and agent turns per thread;
- rework: threads a review sent must-fix items to, or that a review's findings reopened;
- reviews of those threads: started, done, passed, with must-fix, with a significant catch (must-fix items and a fix
  run on them followed), that found nothing (no must-fix and no should-fix), per thread, and what they cost.

A work thread counts under the model and effort most of its work runs in the period ran on; a review under the
reviewed thread's (what the work cost to get right), and once more under its own reviewer's in "reviewers".

Baselines are JSON files in data/baselines: record() writes the numbers of a period there, compare() sets a period
against one. A file written by hand without "metrics" is read for the numbers it has (legacy()).
"""
from __future__ import annotations

import json
import pathlib
import re
import time
from typing import Any

from . import quality, statscache, stats, store, textrules, tokenstats, usage
from .core import config
from . import engines

BASELINES = "baselines"
KINDS = ("work", "review", "orchestrator", "probe")     # and "engine": the decision engine's calls
# which way is better, for the comparison: +1 more is better, -1 less is better
BETTER = {**quality.BETTER, "spend": -1, "spendPerDay": -1, "spendPerThread": -1, "spendPerFinished": -1, "workSpend": -1,
          "threadsPerDay": 1, "finishedPerDay": 1, "decisionsPerThread": -1, "runsPerThread": -1,
          "turnsPerThread": -1, "reworkShare": -1, "reviewsPerThread": -1, "reviewCost": -1,
          "reviewCostPerDay": -1, "reviewsNothingShare": -1, "reviewsPassedShare": 1,
          # a larger share of reviews finding must-fix items, or real defects that then needed a fix: worse work
          "reviewsMustFixShare": -1, "reviewsSignificantShare": -1}
# the numbers a comparison sets side by side: rates and shares, so periods of different length compare
COMPARED = (*quality.BETTER, "spendPerDay", "spendPerThread", "spendPerFinished", "threadsPerDay", "finishedPerDay",
            "decisionsPerThread", "runsPerThread", "turnsPerThread", "reworkShare", "reviewsPerThread",
            "reviewCostPerDay", "reviewsPassedShare", "reviewsNothingShare", "reviewsMustFixShare",
            "reviewsSignificantShare", "reviewsSignificant", "reviewsMustFix")
# reviewsSignificant and reviewsMustFix are counts: shown beside the baseline's, never called better or worse (a longer
# period has more of both); their shares of the period's reviews are what the comparison judges


def _dir() -> pathlib.Path:
    return config.DATA / BASELINES


def _decisions() -> list[dict[str, Any]]:
    out = []
    for p in store.log_files(config.DATA):         # the rotated months too: a period can reach back into one
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"review-' in line or '"complete"' in line or '"cost_usd"' in line:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict):
                        out.append(d)
    return out


def gather(runs: dict[str, dict[str, Any]] | None = None, decisions: list[dict[str, Any]] | None = None,
           events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Everything period() reads: the runs, the review and completion lines of the decision log, and the decisions
    that reached the user (board/stats.py)."""
    if runs is None and decisions is None and events is None:
        facts = statscache.ensure(wait=30)          # the cached facts (board/statscache.py), not a re-read of every file
        if facts is not None:
            return {"runs": facts["runList"], "decisions": facts["decisions"], "events": facts["stats"]["events"],
                    "ownerActions": facts["stats"].get("ownerActions", []), "calls": facts["calls"], "uses": facts["uses"]}
    if runs is None:
        runs, _ = usage.load()
    if decisions is None:
        decisions = _decisions()
    if events is None:
        events = stats.gather(runs=runs)["events"]
    rl = [r for r in runs.values() if isinstance(r.get("at"), (int, float))]
    return {"runs": sorted(rl, key=lambda r: r["at"]), "decisions": decisions, "events": events}


def _at(d: dict[str, Any]) -> float:
    """A decision line's time (read once: the cache keeps it as "_at")."""
    v = d.get("_at")
    return v if isinstance(v, (int, float)) else store.ts(d.get("at"))


def _group(r: dict[str, Any]) -> str:
    return f"{usage._value(r, 'model')} · {usage._value(r, 'effort')}"


def _must(d: dict[str, Any]) -> int:
    if isinstance(d.get("must_count"), int):
        return d["must_count"]
    m = str(d.get("must_fix") or "")
    return 0 if textrules.is_none(m) or not m.strip() else 1        # a line from before the counts were kept


def _r(v: float | None, k: int = 2) -> float | None:
    return round(v, k) if v is not None else None


def period(lo: float, hi: float, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """The numbers of [lo, hi): overall ("total"), per model and effort of the work ("by"), per reviewer ("reviewers")."""
    data = data if data is not None else gather()
    days = max((hi - lo) / 86400, 1e-9)
    runs = data["runs"]
    inside = [r for r in runs if lo <= r["at"] < hi]
    # a thread's group: the model and effort most of its work runs in the period ran on (else its latest run's)
    votes: dict[str, dict[str, int]] = {}
    last: dict[str, str] = {}
    for r in runs:
        if r.get("kind") == "work" and r["at"] < hi:
            last[str(r.get("thread"))] = _group(r)
    for r in inside:
        if r.get("kind") == "work":
            v = votes.setdefault(str(r.get("thread")), {})
            v[_group(r)] = v.get(_group(r), 0) + 1
    group_of = dict(last)
    group_of.update({t: max(v, key=lambda g: v[g]) for t, v in votes.items()})
    review_group = {}
    for r in runs:
        if r.get("kind") == "review" and r["at"] < hi:
            review_group[str(r.get("thread"))] = _group(r)

    dec = [d for d in data["decisions"] if lo <= _at(d) < hi]
    verdicts, conflicts = stats.review_results(data["decisions"], lo, hi)
    results = [d for d in verdicts if not d.get("failed")]
    fixed: dict[str, float] = {}
    for d in data["decisions"]:
        if d.get("decision") == "review-fixed" and _at(d) < hi:
            key = str(d.get("from"))
            fixed[key] = max(fixed.get(key, 0), _at(d))
    found = {str(d.get("from")) for d in data["decisions"] if d.get("decision") == "review-findings" and _at(d) < hi}
    reopened = {str(d.get("thread")) for d in dec if d.get("decision") == "review-findings" and d.get("reopens")}
    started = [d for d in dec if d.get("decision") == "review-thread"]
    finished = {str(d.get("thread")) for d in dec if d.get("decision") == "complete"}
    events = [e for e in data["events"] if lo <= e["at"] < hi]
    # the decision engine's own calls cost too (their cost_usd in the decision log, a repeat marked cost_dup)
    engine: dict[str, float] = {}
    for d in dec:
        if isinstance(d.get("cost_usd"), (int, float)) and not d.get("cost_dup"):
            engine[str(d.get("thread") or "")] = engine.get(str(d.get("thread") or ""), 0.0) + float(d["cost_usd"])
    kind_of = {str(r.get("thread")): str(r.get("kind") or "work") for r in runs}
    review_spend: dict[str, float] = {}
    unpriced_review_runs = 0
    all_runs = {str(r.get("run") or i): r for i, r in enumerate(runs)}
    resolved = usage.resolve_own_runs(all_runs)
    ended = [r for r in all_runs.values() if lo <= (r.get("end") or 0) < hi and r.get("end")]
    amounts = {id(r): usage.known_price(usage.price_parts(r, resolved[rid][1])) for rid, r in all_runs.items()}
    for r in ended:
        if r.get("kind") == "review":
            if (amount := amounts[id(r)]) is not None:
                review_spend[str(r.get("thread"))] = review_spend.get(str(r.get("thread")), 0.0) + amount
            else:
                unpriced_review_runs += 1

    work_at: dict[str, list[float]] = {}          # when each thread's work runs started (a fix run followed a verdict)
    for x in runs:
        if x.get("kind") == "work":
            work_at.setdefault(str(x.get("thread")), []).append(x["at"])

    def fix_followed(d: dict[str, Any]) -> bool:
        rt, at = str(d.get("from") or ""), _at(d)
        if fixed.get(rt, 0) >= at:
            return True
        if "must_count" in d:            # recorded since the board logs "review-fixed": none came
            return False
        # an older line: a work run of the reviewed thread that started after the verdict, within a day
        return any(at <= x < min(at + 86400, hi) for x in work_at.get(str(d.get("thread")), ()))

    def nothing(d: dict[str, Any]) -> bool:
        if d.get("failed"):
            return False
        if isinstance(d.get("should_count"), int):
            return _must(d) == 0 and d["should_count"] == 0
        return _must(d) == 0 and str(d.get("from")) not in found

    def numbers(keep_run, keep_thread, keep_review, everything=False) -> dict[str, Any]:
        rs = [r for r in inside if keep_run(r)]
        work = [r for r in rs if r.get("kind") == "work"]
        wt = {str(r.get("thread")) for r in work}
        n = len(wt)
        consumption = [r for r in ended if keep_run(r)]
        spend_kind = {k: round(sum(amounts[id(r)] or 0 for r in consumption if r.get("kind") == k), 2) for k in KINDS}
        eng = {t: v for t, v in engine.items() if keep_thread(t) and (everything or kind_of.get(t, "work") == "work")}
        spend_kind["engine"] = round(sum(eng.values()), 2)
        measured = [value for r in consumption if (value := amounts[id(r)]) is not None]
        spend = round(sum(measured) + sum(eng.values()), 2) if measured or eng else None
        missing_spend = len(consumption) - len(measured)
        turns = [r["agentTurns"] for r in work if isinstance(r.get("agentTurns"), int)]
        turn_threads = {str(r.get("thread")) for r in work if isinstance(r.get("agentTurns"), int)}
        fin = {t for t in finished if keep_thread(t)}
        ev = [e for e in events if e["thread"] in wt]
        rv = [d for d in results if keep_review(d)]
        rework = {str(d.get("thread")) for d in rv if _must(d) > 0} | {t for t in reopened if keep_thread(t)}
        rework &= wt
        passed = sum(1 for d in rv if d.get("passed"))
        must = sum(1 for d in rv if _must(d) > 0)
        significant = sum(1 for d in rv if _must(d) > 0 and fix_followed(d))
        # of those, the ones from before reviews recorded their counts: whether a fix followed is an estimate there
        guessed = sum(1 for d in rv if _must(d) > 0 and "must_count" not in d and fix_followed(d))
        none_found = sum(1 for d in rv if nothing(d))
        rcost = round(sum(review_spend.get(t, 0.0) for t in {str(d.get("from")) for d in rv}), 2)     # a review thread once
        work_amounts = [(str(r.get("thread")), amount) for r in consumption if r.get("kind") == "work"
                        and (amount := amounts[id(r)]) is not None]
        work_amounts.extend((t, v) for t, v in eng.items() if kind_of.get(t, "work") == "work")
        work_spend = round(sum(v for _, v in work_amounts), 2) if work_amounts else None
        active_amounts = [v for t, v in work_amounts if t in wt]
        finished_amounts = [v for t, v in work_amounts if t in fin]
        return {
            "spend": spend, "spendPerDay": _r(spend / days) if spend is not None else None, "spendByKind": spend_kind, "workSpend": work_spend,
            "spendCoverage": {"pricedRuns": len(measured), "unpricedOrUnreportedRuns": missing_spend},
            "spendStatus": "not measured" if spend is None else "partial" if missing_spend else "measured",
            "spendPerThread": _r(sum(active_amounts) / n) if n and active_amounts else None,
            "spendPerFinished": _r(sum(finished_amounts) / len(fin)) if fin and finished_amounts else None,
            "threads": n, "threadsPerDay": _r(n / days), "finished": len(fin), "finishedPerDay": _r(len(fin) / days),
            "decisions": len(ev), "decisionsPerThread": _r(len(ev) / n) if n else None,
            "runs": len(work), "runsPerThread": _r(len(work) / n, 1) if n else None,
            "turnsPerThread": _r(sum(turns) / len(turn_threads), 1) if turn_threads else None,
            "rework": len(rework), "reworkShare": _r(len(rework) / n) if n else None,
            "reviewsStarted": sum(1 for d in started if keep_thread(str(d.get("thread")))),
            "reviews": len(rv), "reviewsPassed": passed, "reviewsMustFix": must, "reviewsSignificant": significant,
            "reviewsSignificantEstimated": guessed,
            "reviewsNothing": none_found, "reviewsPerThread": _r(len(rv) / n) if n else None,
            "reviewCost": rcost, "reviewCostPerDay": _r(rcost / days),
            "reviewsPassedShare": _r(passed / len(rv)) if rv else None,
            "reviewsNothingShare": _r(none_found / len(rv)) if rv else None,
            "reviewsMustFixShare": _r(must / len(rv)) if rv else None,
            "reviewsSignificantShare": _r(significant / len(rv)) if rv else None,
        }

    total = numbers(lambda r: True, lambda t: True, lambda d: True, everything=True)
    total["reviewConflicts"] = conflicts
    total["reviewsFailed"] = sum(bool(d.get("failed")) for d in verdicts)
    total["observedOwnerActions"] = sum(lo <= a["at"] < hi for a in data.get("ownerActions", []))
    total["unpricedReviewRuns"] = unpriced_review_runs
    groups = sorted({group_of[str(r.get("thread"))] for r in inside if r.get("kind") == "work"})
    by = []
    for g in groups:
        row = numbers(lambda r, g=g: r.get("kind") == "work" and group_of.get(str(r.get("thread"))) == g,
                      lambda t, g=g: group_of.get(t) == g,
                      lambda d, g=g: group_of.get(str(d.get("thread"))) == g)
        # the reviews of these threads cost what their reviewers spent, whichever model those ran on
        row["spendByKind"]["review"] = row["reviewCost"]
        model, effort = g.split(" · ", 1)
        by.append({"model": model, "effort": effort, **row})
    reviewers: dict[str, dict[str, Any]] = {}
    reviewer_seen: dict[str, set[str]] = {}
    for d in results:
        rtid = str(d.get("from") or "")
        g = review_group.get(rtid, "(unknown) · (unknown)")
        x = reviewers.setdefault(g, {"reviews": 0, "cost": 0.0, "passed": 0, "mustFix": 0, "nothing": 0})
        seen_t = reviewer_seen.setdefault(g, set())
        x["reviews"] += 1
        if rtid and rtid not in seen_t:
            seen_t.add(rtid)
            x["cost"] += review_spend.get(rtid, 0.0)
        x["passed"] += 1 if d.get("passed") else 0
        x["mustFix"] += 1 if _must(d) > 0 else 0
        x["nothing"] += 1 if nothing(d) else 0
    rev_rows = []
    for g, x in sorted(reviewers.items()):
        model, effort = g.split(" · ", 1)
        rev_rows.append({"model": model, "effort": effort, **x, "cost": round(x["cost"], 2),
                         "nothingShare": _r(x["nothing"] / x["reviews"])})
    spend_model: dict[str, float] = {}
    for rid, r in all_runs.items():
        if not r.get("end") or not lo <= r["end"] < hi:
            continue
        _, use = resolved[rid]
        for m, amount in ((m, usage.known_price(usage.price_parts(r, {m: u}))) for m, u in use.items()) if use else (
                (r.get("spendBy") or {}).items() if r.get("engine") != engines.CODEX else ()):
            if amount is not None:
                spend_model[m] = spend_model.get(m, 0.0) + float(amount)
    total["spendByModel"] = {m: round(v, 2) for m, v in sorted(spend_model.items(), key=lambda x: -x[1])}
    total.update(quality.summary(lo=lo, hi=hi))
    return {"from": _iso(lo), "to": _iso(hi), "days": round(days, 2), "total": total, "by": by, "reviewers": rev_rows,
            "noSpend": sum(amounts[id(r)] is None for r in ended),
            "spendBasis": "known run amounts by end time and recorded decision costs by decision time",
            "decisionBasis": "owner-facing events on active work",
            "consumption": tokenstats.window(all_runs, data.get("calls", []), data.get("uses", []), lo, hi)}


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def parse_time(v: str | None, default: float) -> float:
    """'2026-12-13' (local midnight), '2026-12-13T05:30Z' / '...:00Z', or seconds since the epoch."""
    s = str(v or "").strip()
    if not s:
        return default
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        y, mo, d = map(int, m.groups())
        return time.mktime((y, mo, d, 0, 0, 0, 0, 0, -1))
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?Z", s)
    if m:
        import calendar
        y, mo, d, h, mi, sec = (int(x or 0) for x in m.groups())
        return float(calendar.timegm((y, mo, d, h, mi, sec, 0, 0, 0)))
    raise ValueError(f"not a time: {s[:40]}")


def span(q: dict[str, list[str]], now: float | None = None) -> tuple[float, float]:
    """The period a query names: from/to, else the last ?days= days (7) up to now."""
    now = time.time() if now is None else now
    days = float((q.get("days") or ["7"])[0])
    if not 1 <= days <= 3650:
        raise ValueError("days must be between 1 and 3650")
    hi = parse_time((q.get("to") or [""])[0], now)
    lo = parse_time((q.get("from") or [""])[0], hi - days * 86400)
    if hi <= lo:
        raise ValueError("the period ends before it starts")
    return lo, hi


# ---- baselines -----------------------------------------------------------------------------------------------------

SLUG = re.compile(r"[^a-z0-9]+")


def read_baselines() -> dict[str, dict[str, Any]]:
    """Every recorded baseline by id (the file's name), as the files say."""
    out: dict[str, dict[str, Any]] = {}
    d = _dir()
    if d.is_dir():
        for p in sorted(d.glob("*.json")):
            try:
                b = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(b, dict):
                out[p.stem] = b
    return out


def summary(bid: str, b: dict[str, Any]) -> dict[str, Any]:
    w = b.get("window") or {}
    return {"id": bid, "name": str(b.get("name") or bid), "recorded": str(b.get("recorded") or ""),
            "from": w.get("from") if isinstance(w, dict) else None,
            "to": w.get("to") if isinstance(w, dict) else None, "byHand": "metrics" not in b}


def baselines() -> list[dict[str, Any]]:
    return [summary(bid, b) for bid, b in read_baselines().items()]


def load(bid: str) -> dict[str, Any]:
    if not re.fullmatch(r"[\w.-]{1,120}", bid or ""):
        raise KeyError(bid)
    p = _dir() / f"{bid}.json"
    if not p.is_file():
        raise KeyError(bid)
    b = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(b, dict):
        raise KeyError(bid)
    return b


def record(name: str, lo: float, hi: float, note: str = "", data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write the numbers of [lo, hi) as a baseline; returns its id and what it holds."""
    name = " ".join(str(name or "").split())[:120] or "baseline"
    p = period(lo, hi, data)
    body = {"name": name, "recorded": _iso(time.time()), "note": " ".join(str(note or "").split())[:500],
            "window": {"from": p["from"], "to": p["to"]},
            "method": "spend at API list prices from run logs (model_usage_since_last_result, else the last "
                      "cumulative modelUsage); Codex and Pi runs log no cost", "metrics": p}
    if (facts := statscache.current()) and data is None:
        from . import scorecard
        body["scorecard"] = scorecard.window(facts, lo, hi)
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    stem = time.strftime("%Y-%m-%d", time.localtime()) + "-" + (SLUG.sub("-", name.lower()).strip("-")[:60] or "baseline")
    bid, i = stem, 2
    while (d / f"{bid}.json").exists():
        bid, i = f"{stem}-{i}", i + 1
    (d / f"{bid}.json").write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"id": bid, **body}


def legacy(b: dict[str, Any]) -> dict[str, Any]:
    """The numbers a baseline written by hand gives: its overnight window's spend and reviews."""
    w = b.get("window") or {}
    win = w.get("overnight") if isinstance(w, dict) else None
    days = None
    if isinstance(win, list) and len(win) == 2:
        try:
            days = (parse_time(win[1], 0) - parse_time(win[0], 0)) / 86400
        except ValueError:
            days = None
    sp = ((b.get("spend_usd") or {}).get("overnight") or {})
    rv = b.get("reviews_overnight") or {}
    out: dict[str, Any] = {}
    if days and days > 0:
        if isinstance(sp.get("total"), (int, float)):
            out["spendPerDay"] = round(sp["total"] / days, 2)
        if isinstance(rv.get("cost_usd"), (int, float)):
            out["reviewCostPerDay"] = round(rv["cost_usd"] / days, 2)
    # its thread counts are threads created in the window, not threads worked on in it (period()): the per-thread
    # numbers would not compare, so they are left out
    total = rv.get("total")
    oc = rv.get("outcome") or {}
    if total:
        if isinstance(oc.get("no_findings"), int):
            out["reviewsNothingShare"] = round(oc["no_findings"] / total, 2)
    # its "significant_real_defect" was judged by hand from the reviews' text, not "must-fix, then a fix run" as
    # period() counts it: not the same measure, so it is not compared
    return {"total": out, "by": [], "days": round(days, 2) if days else None,
            "from": win[0] if isinstance(win, list) else None, "to": win[1] if isinstance(win, list) else None}


def compare(lo: float, hi: float, bid: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """The period's numbers next to the baseline's, with the change and whether it is better or worse."""
    b = load(bid)
    base = b["metrics"] if isinstance(b.get("metrics"), dict) else legacy(b)
    cur = period(lo, hi, data)

    def rows(now: dict[str, Any], then: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for k in COMPARED:
            a, x = now.get(k), then.get(k)
            if a is None and x is None:
                continue
            change = None
            costs = k.startswith(("spend", "reviewCost"))
            compatible = not costs or now.get("spendStatus") == then.get("spendStatus") == "measured"
            if compatible and isinstance(a, (int, float)) and isinstance(x, (int, float)) and x:
                change = round((a - x) / abs(x), 3)
            verdict = None
            if change is not None and abs(change) >= 0.05 and k in BETTER:
                verdict = "better" if change * BETTER[k] > 0 else "worse"
            row = {"metric": k, "now": a, "baseline": x, "change": change, "verdict": verdict}
            if now.get(k + "Estimated"):
                row["estimated"] = now[k + "Estimated"]      # this many of the period's count are estimates
            out.append(row)
        return out

    base_by = {(g.get("model"), g.get("effort")): g for g in base.get("by") or []}
    by = [{"model": g["model"], "effort": g["effort"], "rows": rows(g, base_by.get((g["model"], g["effort"]), {}))}
          for g in cur["by"]]
    return {"period": cur, "baseline": {"id": bid, "name": b.get("name") or bid, "recorded": b.get("recorded"),
                                        "byHand": "metrics" not in b, "from": base.get("from"), "to": base.get("to"),
                                        "days": base.get("days"), "total": base.get("total") or {}},
            "rows": rows(cur["total"], base.get("total") or {}), "by": by}
