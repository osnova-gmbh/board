"""Episode clocks, competing outcomes and experimental conditional survival. All internal times are UTC seconds."""

from bisect import bisect_left
from collections import Counter, defaultdict
from itertools import groupby, pairwise
from typing import Any

from .measurements import DAY, Row, emit, metric, number, percentile, rate, union

REASONS = ("paused", "human", "upstream", "review", "CI", "running", "idle")
_previous: dict[str, tuple] = {}


def transition(state: Row) -> None:
    """Called under store.lock, only on durable state changes. No I/O here."""
    from . import status

    waiting = {p.get("thread") for p in state.get("permissions", []) if p.get("state") in ("waiting", "deciding")}
    threads = state["threads"]
    # Pre-index latest non-review message in ONE reverse pass for threads that might satisfy asks_user().
    need_last: set[str] = set()
    for tid, t in threads.items():
        if tid == "ORCH" or t.get("kind") in ("review", "probe") or not t.get("created") or t.get("status") == "done":
            continue
        if t.get("complete") or tid in waiting or t.get("deciding") or t.get("run") == "running" or t.get("localWorktreePending"):
            continue
        ld = t.get("lastDecision")
        if isinstance(ld, dict) and (ld.get("kind") in status.ASKS_USER_KINDS or (ld.get("kind") == "park" and ld.get("words") == "asks you")):
            need_last.add(tid)
    last_by_tid: dict[str, Any] = {}
    if need_last:
        for m in reversed(state.get("messages") or ()):
            if not isinstance(m, dict):
                continue
            mtid = m.get("thread")
            if mtid in need_last and mtid not in last_by_tid and m.get("state") != "deleted" and not m.get("review") and not m.get("reviewThread"):
                last_by_tid[mtid] = m
                if len(last_by_tid) == len(need_last):
                    break
    for tid, t in threads.items():
        if tid == "ORCH" or t.get("kind") in ("review", "probe") or not t.get("created"):
            continue
        episode = t.get("episodeId", tid)
        if t.get("status") == "done":
            _previous.pop(tid, None)
            continue
        flags = set()
        if t.get("hold") or t.get("snoozeUntil"):
            flags.add("paused")
        if t.get("complete") or tid in waiting or status.asks_user(tid, t, last_msg=last_by_tid.get(tid)):
            flags.add("human")
        if status.waiting_review(t):
            flags.add("review")
        for wait in (t.get("startWhen"), t.get("waitFor")):
            if isinstance(wait, dict):
                for cond in wait.get("conds") or []:
                    flags.add("CI" if "green" in cond or cond.get("is") in ("green", "failed") or "run" in cond else "upstream")
        if t.get("run") == "running":
            flags.add("running")
        reasons = tuple(x for x in REASONS if x in flags) or ("idle",)
        ready = bool(t.get("complete"))
        key = (episode, reasons, ready, t.get("runId"))
        if _previous.get(tid) != key:
            emit("state", thread=tid, episodeId=episode, reasons=reasons, ready=ready, run=t.get("runId"))
            _previous[tid] = key


def close(tid: str, t: Row, route: str, human: bool, actor: str = "", *, rejected: bool = False) -> None:
    if tid == "ORCH" or t.get("kind") in ("probe", "review") or t.get("status") == "done":
        return
    from . import status

    accepted = bool(human and t.get("complete"))
    status.close_lifecycle(t, accepted=accepted, rejected=rejected)
    emit(
        "thread-accepted-done" if accepted else "closed",
        thread=tid,
        episodeId=t.get("episodeId", tid),
        route=route,
        actor=actor or ("user" if human else "other"),
        version=t.get("updated"),
    )


def run_digest(runs: list[Row]) -> dict[str, Row]:
    """What the work runs add to each episode, in the order episodes() meets them: the same for every snapshot that
    holds the same run list, so a snapshot works it out once (scorecard keeps it with the list)."""
    out: dict[str, Row] = {}
    for r in runs:
        if r.get("kind") == "work" and not r.get("backfilled") and r.get("thread") and r["thread"] != "ORCH":
            tid = r.get("thread") or ""
            d = out.setdefault(r.get("episodeId") or tid, dict(thread=tid, work=[], progress=[]))
            d["work"].append(r)
            d["progress"].append(r["at"])
            if r.get("outcome") == "answered" and number(r.get("end")):
                d["progress"].append(r["end"])
            if "launch" not in d:
                d.update(launch=r["at"], dimensions=[r.get(k) for k in ("size", "engine", "where", "repo")], sizeSource=r.get("sizeSource"))
            elif d["dimensions"][1] != r.get("engine"):
                d["mixed"] = True
    return out


def row_digest(rows: list[Row]) -> dict[str, Row]:
    """What the measurements add to each episode, in the order episodes() meets them (see run_digest)."""
    out: dict[str, Row] = {}
    for r in rows:
        tid = r.get("thread") or ""
        if not tid or tid == "ORCH":
            continue
        d = out.setdefault(r.get("episodeId") or tid, dict(thread=tid, states=[], progress=[], prs={}))
        k, at = r["metric"], r["at"]
        if k == "created":
            d["created"] = at
        if k == "state":
            reason = next((x for x in REASONS if x in (r.get("reasons") or [])), "unknown")
            d["states"].append((at, reason))
            if not r.get("ready"):
                d.pop("ready", None)
            else:
                d.setdefault("ready", at)
        if k in ("pr", "merge", "green", "prClosed") and r.get("repo") and r.get("pr"):
            d["prs"].setdefault((r["repo"], r["pr"]), {}).setdefault(k, at)
        if k == "thread-accepted-done":
            d.setdefault("done", at)
        if k == "closed":
            d["closed"] = at
        if k in ("pr", "merge", "green", "verdict", "progress"):
            d["progress"].append(at)
    return out


def episodes(rows: list[Row], runs: list[Row], threads: dict[str, Row], *,
             runs_digest: dict[str, Row] | None = None, rows_digest: dict[str, Row] | None = None) -> list[Row]:
    """runs_digest, rows_digest: run_digest(runs) and row_digest(rows), when the caller keeps them between snapshots.
    Neither threads nor the work runs set what the measurements set (ready, done, closed, prs), and the threads set no
    launch: so each part's effect is worked out on its own, and applied in the same order as a single pass."""
    from . import store

    result: dict[str, Any] = {}

    def get(tid: str, ep: str) -> Row:
        return result.setdefault(ep, dict(thread=tid, episodeId=ep, states=[], progress=[], work=[], prs={}, reopened=tid != ep))

    for tid, t in threads.items():
        if tid != "ORCH" and t.get("kind") not in ("review", "probe") and t.get("created"):
            e = get(tid, t.get("episodeId", tid))
            if not e["reopened"]:
                e["created"] = store.ts(t["created"]) or None
            e["inactive"] = t.get("status") == "done"
    for ep, d in (runs_digest if runs_digest is not None else run_digest(runs)).items():
        e = get(d["thread"], ep)
        e["work"].extend(d["work"])
        e["progress"].extend(d["progress"])
        if "launch" in d:
            e.update(launch=d["launch"], dimensions=list(d["dimensions"]), sizeSource=d["sizeSource"])
        if d.get("mixed"):
            e["mixed"] = True
    for ep, d in (rows_digest if rows_digest is not None else row_digest(rows)).items():
        e = get(d["thread"], ep)
        if "created" in d:
            e["created"] = d["created"]
        e["states"].extend(d["states"])
        if "ready" in d:
            e["ready"] = d["ready"]
        for key, pr in d["prs"].items():
            e["prs"][key] = dict(pr)
        if "done" in d:
            e["done"] = d["done"]
        if "closed" in d:
            e["closed"] = d["closed"]
        e["progress"].extend(d["progress"])
    for e in result.values():
        prs = [p for p in e["prs"].values() if "pr" in p]
        if prs:
            e.update(min(prs, key=lambda p: p["pr"]))
        e["states"].sort()
    return [e for e in result.values() if e.get("created")]


def phase(e: Row, at: float) -> str:
    return next((r for t, r in reversed(e["states"]) if t <= at), "unknown")


def cohorts(histories: list[Row]) -> dict[tuple[Any, Any, Any], list[Row]]:
    """The histories estimate() can compare with, grouped by what every comparison tier shares (reopened, size, where),
    each group by creation time: an estimate then reads one group's 60 days instead of every history."""
    groups: dict[tuple[Any, Any, Any], list[Row]] = defaultdict(list)
    for e in histories:
        dims = e.get("dimensions")
        if e.get("mixed") or not dims:
            continue
        try:
            groups[e["reopened"], dims[0], dims[2]].append(e)
        except TypeError:
            continue
    for group in groups.values():
        group.sort(key=lambda e: e["created"])
    return groups


def _candidates(target: Row, histories: list[Row], index: dict[tuple[Any, Any, Any], list[Row]] | None,
                now: float) -> list[Row]:
    if index is None:
        return histories
    dims = target["dimensions"]
    try:
        group = index.get((target["reopened"], dims[0], dims[2])) or []
    except TypeError:
        return histories
    starts = [e["created"] for e in group]
    return group[bisect_left(starts, now - 60 * DAY):bisect_left(starts, now)]


def estimate(target: Row, histories: list[Row], end: str, now: float,
             index: dict[tuple[Any, Any, Any], list[Row]] | None = None) -> Row:
    """index: cohorts(histories), when the caller makes many estimates over the same histories."""
    age = now - target["created"]
    current = phase(target, now)
    dims = target.get("dimensions", [])
    info = dict(asOf=now, age=age, phase=current, dimensions=dims, p50=None, p90=None, status="insufficient comparable history")
    if target.get(end, now + 1) <= now:
        return dict(info, status="reached")
    if current in REASONS[:5]:
        return dict(info, status="awaiting prerequisite")
    if not dims or not all(dims) or current == "unknown" or target.get("mixed"):
        return info
    pool = _candidates(target, histories, index, now)
    for tier, indices in (("exact", (0, 1, 2, 3)), ("pooled repositories", (0, 1, 2)), ("pooled repositories and engines", (0, 2))):
        samples = []
        cohort = events = competing = 0
        tier_pool = pool
        if index is not None:
            # the pool already shares (reopened, size, where); the tier adds the engine, then the repository
            extra = [i for i in indices if i not in (0, 2)]
            tier_pool = [e for e in pool if all(e["dimensions"][i] == dims[i] for i in extra)] if extra else pool
        for e in tier_pool:
            start = e["created"]
            if (
                e is target
                or e.get("mixed")
                or not e.get("dimensions")
                or not now - 60 * DAY <= start < now
                or e["reopened"] != target["reopened"]
            ):
                continue
            if (index is None and any(dims[i] != e["dimensions"][i] for i in indices)) or e.get("launch", now + 1) > min(now, start + age):
                continue
            # Cohort support is measured before conditioning on survival to
            # this age. Only matching survivors enter the residual curve.
            finish = e.get(end, now + 1)
            stop = min(e.get("closed", now + 1), e.get("done", now + 1) if end == "pr" else now + 1)
            cohort += 1
            events += int(finish <= now and finish <= stop)
            at = start + age
            if at >= now or min(finish, stop) <= at or phase(e, at) != current:
                continue
            if (e.get("pr", now + 1) <= at) != (target.get("pr", now + 1) <= now):
                continue
            if stop <= now and stop < finish:
                competing += 1
                continue
            samples.append((min(now, finish) - at, finish <= now))
        n = len(samples)
        count = sum(hit for _, hit in samples)
        info.update(tier=tier, samples=cohort, events=events, censored=n - count, competing=competing, atRisk=n,
                    landmarkEvents=count)
        if cohort < 30 or events < 20 or n < 10:
            continue
        survival = 1.0
        for duration, items in groupby(sorted(samples), key=lambda x: x[0]):
            group = list(items)
            survival *= 1 - sum(hit for _, hit in group) / n
            n -= len(group)
            for key, cut in (("p50", 0.5), ("p90", 0.1)):
                if survival <= cut + 1e-12 and info[key] is None:
                    info[key] = duration
        return dict(info, status="experimental" if not competing else "experimental · competing outcomes excluded")
    return info


def snapshot(history: list[Row], now: float) -> list[Row]:
    wip = []
    index = cohorts(history)
    for e in history:
        if e.get("inactive") or e.get("closed") or e.get("done") or e["created"] > now:
            continue
        age = now - e["created"]
        progress = max(e["progress"], default=None)
        wip.append(
            dict(
                thread=e["thread"],
                age=age,
                bucket=("<1h", "1–4h", "4–24h", "≥24h")[sum(age >= x for x in (3600, 14400, DAY))],
                stalledAge=now - progress if progress else None,
                phase=phase(e, now),
                mixed=e.get("mixed", False),
                eta={k: estimate(e, history, k, now, index) for k in ("pr", "done")},
            )
        )
    return wip


def clocks(history: list[Row], rows: list[Row], lo: float, hi: float, by_metric: dict[str, list[Row]] | None = None) -> Row:
    """by_metric: rows grouped by metric (measurements.group_by_metric); else the rows are scanned."""
    metrics = {}
    for key, start, end in (
        ("dispatchWaitMs", "created", "launch"),
        ("creationToFirstPRMs", "created", "pr"),
        ("prToMergeMs", "pr", "merge"),
        ("creationToAcceptedDoneMs", "created", "done"),
        ("acceptanceLagMs", "ready", "done"),
        ("mergeToAcceptanceMs", "merge", "done"),
        ("firstGreenMs", "pr", "green"),
    ):
        cohort = [e for e in history if lo <= e.get(end, 0) < hi]
        values = [1000 * (e[end] - e[start]) for e in cohort if e.get(start) and e[start] <= e[end]]
        metrics[key] = metric(
            lo,
            hi,
            "ms",
            "episodes",
            len(values),
            percentile(values, 0.5),
            missing=len(cohort) - len(values),
            p90=percentile(values, 0.9),
            censored=sum(e.get(start, hi) < hi <= e.get(end, hi) and not e.get("closed") for e in history),
            closed=sum(bool(e.get("prClosed") or e.get("closed")) for e in history if not e.get(end)),
        )
    created = [e for e in history if lo <= e["created"] < hi]
    metrics["completionShare"] = rate(lo, hi, "creation cohort", sum(e.get("done", hi) < hi for e in created), len(created))
    times: dict[str, float] = {}
    rework = tagged = 0.0
    for e in history:
        if e.get("inactive") and not (e.get("done") or e.get("closed")):
            continue
        stop = min(hi, e.get("done", hi), e.get("closed", hi))
        points = [(e["created"], "unknown"), *e["states"], (stop, "end")]
        for (seg_start, reason), (seg_end, _) in pairwise(points):
            a, b = max(seg_start, lo), min(stop, seg_end)
            if a >= b:
                continue
            times[reason] = times.get(reason, 0.0) + (b - a)
            if reason == "running":
                spans = [(max(a, r["at"]), min(b, r.get("end", b)), r.get("runPurpose")) for r in e["work"]]
                tagged += union((x, y) for x, y, k in spans if k in ("work", "rework"))
                rework += union((x, y) for x, y, k in spans if k == "rework")
    running = times.get("running", 0.0)
    unknown = times.get("unknown", 0.0)
    metrics["activeShare"] = rate(lo, hi, "state seconds", running, sum(times.values()) - unknown, unknown)
    metrics["reworkTimeShare"] = rate(lo, hi, "active seconds", rework, tagged, max(0.0, running - tagged))
    merge_rows = by_metric.get("merge") or [] if by_metric is not None else [r for r in rows if r["metric"] == "merge"]
    merges = sorted({(r.get("repo"), r.get("pr")): r["at"] for r in merge_rows if r["at"] < hi}.values())
    gaps = [(b - a) / 60 for a, b in pairwise(merges) if b >= lo]
    metrics["mergeGap"] = metric(lo, hi, "min", "GitHub", len(gaps), percentile(gaps, 0.5), p90=percentile(gaps, 0.9))
    for name, stamps in (("mergedPerDay", merges), ("acceptedPerDay", [e["done"] for e in history if e.get("done")])):
        n = sum(lo <= t < hi for t in stamps)
        daily = Counter(int(t // DAY) for t in stamps if lo <= t < hi)
        metrics[name] = metric(
            lo,
            hi,
            "/day",
            "delivery",
            n,
            n * DAY / (hi - lo) if stamps and hi > lo else None,
            daily={str(d * DAY): daily[d] for d in range(int(lo // DAY), int((hi - 0.001) // DAY) + 1)} if stamps else {},
        )
    return dict(metrics=metrics, seconds=dict(times))


def quota(rows: list[Row], lo: float, hi: float, by_metric: dict[str, list[Row]] | None = None) -> dict[str, list[Row]]:
    """Compare only readings in [lo, hi) within one entitlement and model family. by_metric: rows grouped by metric."""
    pools = defaultdict(list)
    for r in (by_metric.get("quota") or [] if by_metric is not None else rows):
        if (
            r["metric"] == "quota"
            and number(r.get("used"))
            and r["used"] <= 1
            and number(r.get("reset"))
            and number(r.get("start"))
            and lo <= r["at"] < hi
            and r["start"] <= r["at"] < r["reset"]
        ):
            pools[(r.get("provider"), r.get("pool"), r.get("family"), r["start"], r["reset"])].append(r)
    result: dict[str, list] = {"Claude": [], "Codex": [], "Gemini": []}
    for (provider, pool, family, start, reset), samples in pools.items():
        samples.sort(key=lambda r: r["at"])
        a, b = samples[0], samples[-1]
        burn = (b["used"] - a["used"]) * 100 * DAY / (b["at"] - a["at"]) if b["at"] > a["at"] and b["used"] >= a["used"] else None
        if provider in result:
            result[provider].append(
                dict(
                    pool=pool,
                    family=family,
                    start=start,
                    firstObservedAt=a["at"],
                    samples=len(samples),
                    observedAt=b["at"],
                    used=b["used"],
                    reset=reset,
                    burn=burn,
                    target=100 / 7 if reset - start == 7 * DAY else None,
                    pace=(b["at"] - start) * 100 / (reset - start),
                    exhaustion=b["at"] + (1 - b["used"]) * 100 * DAY / burn if burn else None,
                )
            )
    return result


def backtest(history: list[Row], now: float) -> list[Row]:
    """Rolling origins at five minutes. Score held-out, observed outcomes only, grouped by launch tuple."""
    scores = defaultdict(list)
    candidates = sorted((e for e in history if e.get("dimensions") and e["created"] < now - 300), key=lambda e: e["created"])
    index = cohorts(history)
    for target in candidates[-50:]:
        origin = target["created"] + 300
        if target.get("launch", now) > origin:
            continue
        for end in ("pr", "done"):
            if not origin < target.get(end, origin) <= now:
                continue
            prediction = estimate(target, history, end, origin, index)
            for q in ("p50", "p90"):
                if prediction[q] is not None:
                    error = prediction[q] - (target[end] - origin)
                    scores[(tuple(target["dimensions"]), end, q)].append(error)
    return [
        dict(
            dimensions=dims,
            endpoint=end,
            quantile=q,
            n=len(errors),
            coverage=sum(x >= 0 for x in errors) / len(errors),
            maeSeconds=sum(map(abs, errors)) / len(errors),
        )
        for (dims, end, q), errors in scores.items()
    ]
