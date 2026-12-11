"""The stats page's metrics: how many threads the board gets through, how big and complex they are, what they produce
(pull requests, reviews), and how often a decision still reached the user.

Every metric is a moving average over a trailing 7-day window. The page shows its value now, the value 7 days ago
(its trend), and the series over the chosen period (one point per hour for "day", per day for "week" and "month").

Sources, all read-only: the run ledger (board/usage.py), data/decisions.jsonl, the permission cards and messages in
state.json, and the archived messages in data/archive. Filters (engine, model, effort, repo, where, kind) select runs;
a thread counts when one of its runs in the window matches, and so do its decisions, pull requests and reviews.

What counts:
- threads: work threads (not the orchestrator, reviews or probes) with at least one run in the window.
- turns: agent runs of those threads; tokens: new input + cache writes + output of those runs (cache reads left out).
- complexity: the orchestrator's triage size on the thread (small 1, medium 2, large 3, hierarchical 4); a thread
  without one gets an estimate from its first message, counted as estimated.
- decisions that reached the user, by why: "engine" (the decision engine asked, paused or parked), "orchestrator"
  (the orchestrator's own reply asked something), "card" (a permission card the user answered or that waited for
  them), "failed" (a run broke off), "done" (the goal looked reached: accept as done).
- pull requests: GitHub pull request links in the threads' answers; merged when an answer with the link says merged.
- reviews: answered review messages, by kind, and those whose MUST FIX line names something.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from . import config, store, textrules, usage

WINDOW = 7 * 86400
SIZE_SCORE = {"small": 1, "medium": 2, "large": 3, "hierarchical": 4}
REASONS = ("engine", "orchestrator", "card", "failed", "done")
PR_RE = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
MERGED_RE = re.compile(r"(?i)\bmerged\b")
LARGE_RE = re.compile(r"(?i)(##\s*task\s*\d|\btask\s+\d+\s+of\b|tasks\.md|parallel agents|one thread per task)")


# ---- the inputs ----------------------------------------------------------------------------------------------------

def _messages(state: dict[str, Any]) -> list[dict[str, Any]]:
    msgs = list(state.get("messages") or [])
    seen = {m.get("id") for m in msgs}
    arch = config.DATA / "archive"
    if arch.is_dir():
        for a in sorted(arch.glob("*.json")):
            try:
                data = json.loads(a.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            items = data.get("messages") if isinstance(data, dict) else data
            for m in items or []:
                if isinstance(m, dict) and m.get("thread") and m.get("id") not in seen:
                    msgs.append(m)
                    seen.add(m.get("id"))
    return msgs


def _decision_log() -> list[dict[str, Any]]:
    out = []
    p = config.DATA / "decisions.jsonl"
    if p.exists():
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"ask-user"' in line or '"pause"' in line or '"park"' in line or '"complete"' in line:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict):
                        out.append(d)
    return out


def estimate_size(first: str) -> str:
    """A size for a thread the orchestrator never sized, from its first message: a task list or a plan is large, a few
    lines small, the rest medium."""
    text = first or ""
    if LARGE_RE.search(text):
        return "large"
    if len(text) < 700:
        return "small"
    return "medium" if len(text) < 4000 else "large"


def gather(state: dict[str, Any] | None = None, runs: dict[str, dict[str, Any]] | None = None,
           decisions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Everything the metrics need, as plain lists with epoch times."""
    if state is None:
        with store.lock:
            state = {"threads": json.loads(json.dumps(store.state.get("threads") or {})),
                     "messages": json.loads(json.dumps(store.state.get("messages") or [])),
                     "permissions": json.loads(json.dumps(store.state.get("permissions") or []))}
        msgs = _messages(state)
    else:
        msgs = list(state.get("messages") or [])
    if runs is None:
        runs, _ = usage.load()
    if decisions is None:
        decisions = _decision_log()
    threads = state.get("threads") or {}

    # run tokens: Claude's are its conversation's running total, so a run's own share is the step from the run before
    by_thread: dict[str, list[dict[str, Any]]] = {}
    for r in runs.values():
        if isinstance(r.get("at"), (int, float)):
            by_thread.setdefault(str(r.get("thread")), []).append(r)
    run_list = []
    for rs in by_thread.values():
        prev: float = 0
        for r in sorted(rs, key=lambda x: x["at"]):
            tok = r.get("tokens")
            own = None
            if isinstance(tok, (int, float)):
                if r.get("cum") and r.get("kind") != "review":
                    own = tok - prev if tok >= prev else tok      # smaller: a new conversation began
                    prev = tok
                else:
                    own = tok
            run_list.append(dict(r, own=own))

    # sizes: the orchestrator's, else an estimate from the thread's first message
    first: dict[str, str] = {}
    for m in msgs:
        if m.get("thread") and m["thread"] not in first and m.get("text"):
            first[m["thread"]] = m["text"]
    sizes = {}
    for tid, t in threads.items():
        s = t.get("size")
        sizes[tid] = (s, False) if s in SIZE_SCORE else (estimate_size(first.get(tid, "")), True)

    events = []
    for d in decisions:
        k, at, tid = d.get("decision"), store.ts(d.get("at")), str(d.get("thread") or "")
        if not at or not tid:
            continue
        if k in ("ask-user", "pause", "park"):
            events.append({"at": at, "thread": tid, "why": "engine"})
        elif k == "complete":
            events.append({"at": at, "thread": tid, "why": "done"})
    for p in state.get("permissions") or []:
        if not p.get("auto") or p.get("by") == "no answer":            # the user answered it, or it waited for them
            at = store.ts(p.get("at"))
            if at and p.get("thread"):
                events.append({"at": at, "thread": str(p["thread"]), "why": "card"})
    prs: dict[str, dict[str, Any]] = {}
    reviews = []
    for m in msgs:
        tid, ans, at = str(m.get("thread") or ""), m.get("answer") or "", store.ts(m.get("answeredAt"))
        if not at or not tid:
            continue
        if m.get("state") == "failed" and not m.get("limit") and tid != "ORCH" and not m.get("review"):
            events.append({"at": at, "thread": tid, "why": "failed"})
        if m.get("state") != "answered" or not ans:
            continue
        if tid == "ORCH" and not m.get("by_orch"):
            if not textrules.is_none(textrules.parse_summary(ans).get("needs") or ""):
                events.append({"at": at, "thread": tid, "why": "orchestrator"})
        if m.get("review"):
            must = (textrules.parse_summary(ans).get("must_fix") or "").strip()
            reviews.append({"at": at, "thread": tid, "kind": str(m["review"]),
                            "mustFix": bool(must) and not re.match(r"(?i)^(nothing|none|-)\b", must)})
        merged = bool(MERGED_RE.search(ans))
        for o, r, n in PR_RE.findall(ans):
            key = f"{o}/{r}#{n}".lower()
            pr = prs.setdefault(key, {"pr": key, "thread": tid, "opened": at, "merged": None})
            pr["opened"] = min(pr["opened"], at)
            if merged and (pr["merged"] is None or at < pr["merged"]):
                pr["merged"] = at
    return {"runs": run_list, "events": events, "prs": list(prs.values()), "reviews": reviews, "sizes": sizes}


# ---- one window ----------------------------------------------------------------------------------------------------

def _match(r: dict[str, Any], flt: dict[str, set[str]]) -> bool:
    return all(usage._value(r, d) in vals for d, vals in flt.items())


def window(data: dict[str, Any], lo: float, hi: float, flt: dict[str, set[str]]) -> dict[str, Any]:
    """The metrics over [lo, hi)."""
    days = (hi - lo) / 86400
    rs = [r for r in data["runs"] if lo <= r["at"] < hi and _match(r, flt)]
    allowed = {str(r.get("thread")) for r in rs}
    work = [r for r in rs if r.get("kind") == "work"]
    wt = {str(r.get("thread")) for r in work}
    n = len(wt)
    toks = [r["own"] for r in work if isinstance(r.get("own"), (int, float))]
    tok_threads = {str(r.get("thread")) for r in work if isinstance(r.get("own"), (int, float))}
    sizes = [data["sizes"].get(t, ("small", True)) for t in wt]
    hours = sum(max(0.0, min(float(r.get("end") or r["at"]), hi) - r["at"]) for r in rs) / 3600
    # with no filter every decision counts (also those of a thread whose runs are older than the window)
    keep = (lambda tid: True) if not flt else (lambda tid: tid in allowed)
    ev = [e for e in data["events"] if lo <= e["at"] < hi and keep(e["thread"])]
    why = {k: sum(1 for e in ev if e["why"] == k) for k in REASONS}
    prs_o = [p for p in data["prs"] if lo <= p["opened"] < hi and keep(p["thread"])]
    prs_m = [p for p in data["prs"] if p["merged"] and lo <= p["merged"] < hi and keep(p["thread"])]
    rv = [x for x in data["reviews"] if lo <= x["at"] < hi and keep(x["thread"])]
    kinds: dict[str, int] = {}
    for x in rv:
        kinds[x["kind"]] = kinds.get(x["kind"], 0) + 1
    rnd = lambda v, k=2: round(v, k) if v is not None else None
    return {
        "threads": n, "threadsPerDay": rnd(n / days), "threadsPerHour": rnd(n / days / 24, 3),
        "turnsPerThread": rnd(len(work) / n, 1) if n else None,
        "tokensPerThread": round(sum(toks) / len(tok_threads)) if tok_threads else None,
        "complexity": rnd(sum(SIZE_SCORE[s] for s, _ in sizes) / n) if n else None,
        "complexityEstimated": sum(1 for _, est in sizes if est),
        "decisions": len(ev), "decisionsBy": why,
        "decisionsPerDay": rnd(len(ev) / days), "decisionsPerHour": rnd(len(ev) / days / 24, 3),
        "decisionsPerThread": rnd(len(ev) / n) if n else None,
        "decisionsPerWorkHour": rnd(len(ev) / hours) if hours > 0.01 else None,
        "agentHours": rnd(hours, 1), "runs": len(rs),
        "prsOpened": len(prs_o), "prsMerged": len(prs_m),
        "reviews": len(rv), "reviewsBy": kinds, "reviewsMustFix": sum(1 for x in rv if x["mustFix"]),
    }


SERIES_KEYS = ("threadsPerDay", "decisionsPerThread", "turnsPerThread", "tokensPerThread", "complexity",
               "prsOpened", "prsMerged", "reviews", "decisionsPerHour", "decisionsPerWorkHour")


# the stated goals (board-settings.json "goals"): metric on the page, the setting's name, direction, label
GOAL_METRICS = (("threadsPerDay", "threadsPerDay", "up"), ("decisionsPerThread", "decisionsPerThread", "down"),
                ("complexity", "minComplexity", "up"))


def goals_block(cur: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per goal set in the settings, judged on the 7-day window now: metric, target, value, direction
    ("up": the value should reach the target, "down": stay at or under it) and met. No value yet is not met."""
    targets = config.goals()
    out = []
    for metric, key, direction in GOAL_METRICS:
        if key not in targets:
            continue
        v, t = cur.get(metric), targets[key]
        met = v is not None and (v >= t if direction == "up" else v <= t)
        out.append({"metric": metric, "target": t, "value": v, "direction": direction, "met": met})
    return out


def report(period: str = "week", filters: dict[str, list[str]] | None = None, data: dict[str, Any] | None = None,
           now: float | None = None) -> dict[str, Any]:
    """The page's numbers: each metric now (7-day window ending now), 7 days earlier, and as a series over the
    period (a 7-day window ending at every hour or day)."""
    period = period if period in usage.PERIODS else "week"
    flt = {k: set(v) for k, v in (filters or {}).items() if k in usage.DIMS and v}
    data = data if data is not None else gather()
    now = time.time() if now is None else now
    n_points, step = usage.PERIODS[period]
    ends = [now - (n_points - 1 - i) * step for i in range(n_points)]
    points = [window(data, e - WINDOW, e, flt) for e in ends]
    cur, before = points[-1], window(data, now - 2 * WINDOW, now - WINDOW, flt)
    fmt = "%H:00" if step == 3600 else "%a %d %b"
    return {
        "period": period, "window": "7 days", "filters": {k: sorted(v) for k, v in flt.items()},
        "now": cur, "before": before, "goals": goals_block(cur),
        "series": {"labels": [time.strftime(fmt, time.localtime(e)) for e in ends],
                   **{k: [p[k] for p in points] for k in SERIES_KEYS}},
        "reasons": list(REASONS),
    }
