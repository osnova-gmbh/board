"""Versioned, content-free measurements. Legacy scalar samples stay in quality.summary."""

import json
import math
import queue
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from statistics import median
from typing import Any

from . import generations, pricing, quality

Row = dict[str, Any]
DAY = 86400
RATES = (
    "mutationKillRate",
    "realVsMockTestRatio",
    "firstPassGreenRate",
    "reviewMustFixCatchRate",
    "uiScopeCreepRejectionRate",
    "visualRegressionFailRate",
)
SAMPLES = ("coldLoadMs", "ssePayloadKB", "statsLatencyMs")
_pending: queue.Queue[tuple[Any, Row]] = queue.Queue(8192)
_worker: threading.Thread | None = None
_lock = threading.Lock()
lost = 0


def number(v: Any) -> bool:
    return type(v) in (float, int) and 0 <= v < math.inf


def event(metric: str, event_id: str, at: float, source: str, **fields: Any) -> Row:
    if not event_id or not source or not number(at):
        raise ValueError("invalid event")
    return {
        "gen": generations._last or None,
        "repo": None,
        "eligible": True,
        **fields,
        "schema": 2,
        "metric": metric,
        "eventId": event_id,
        "at": at,
        "source": source,
        "observedAt": time.time(),
    }


def append(path: Path, row: Row) -> None:
    with quality._lock, path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row, allow_nan=False) + "\n")


# Keep each live observation, but only for the two rolling weeks. These
# high-volume samples are read on the normal refresh, never a cache trigger.
LIVE = ("statsLatencyMs", "ssePayloadKB")


def live_files(ledger: Path, now: float) -> list[Path]:
    today = int(now // DAY)
    return [ledger.parent / "stats-live" / f"{day}.jsonl" for day in range(today - 14, today + 1)]


def _write() -> None:
    global lost
    active: Path | None = None
    while True:
        path, row = _pending.get()
        try:
            if row["metric"] in LIVE:
                day = int(row["at"] // DAY)
                path = path.parent / "stats-live" / f"{day}.jsonl"
                if active != path:
                    path.parent.mkdir(exist_ok=True)
                    for old in path.parent.glob("*.jsonl"):
                        if old.stem.isdecimal() and int(old.stem) < day - 14:
                            old.unlink(missing_ok=True)
                    active = path
            append(path, row)
        except (ValueError, OSError, TypeError):
            lost += 1
        finally:
            _pending.task_done()


_first_pass_seen: set[str] = set()
_first_pass_ledger = ""


def _enqueue(row: Row) -> None:
    global _worker, lost
    with _lock:
        if _worker is None:
            _worker = threading.Thread(target=_write, daemon=True, name="quality-writer")
            _worker.start()
    try:
        _pending.put_nowait((quality.LEDGER, row))
    except queue.Full:
        lost += 1


def emit(metric: str, **fields: Any) -> None:
    row = event(metric, uuid.uuid4().hex, time.time(), "board", **fields)
    _enqueue(row)


def emit_idempotent(metric: str, event_id: str, at: float, source: str, **fields: Any) -> None:
    """Emit a schema-2 measurement with a deterministic eventId outside store.lock."""
    try:
        row = event(metric, event_id, at, source, **fields)
    except ValueError:
        return
    _enqueue(row)


def _first_pass_recorded(eid: str) -> bool:
    """Return True if firstPassGreenRate for eventId was already emitted (process cache + ledger check)."""
    global _first_pass_ledger
    cur = str(quality.LEDGER)
    if _first_pass_ledger != cur:
        _first_pass_seen.clear()
        if quality.LEDGER.exists():
            try:
                for line in quality.LEDGER.read_text(encoding="utf-8", errors="replace").splitlines():
                    if '"firstPassGreenRate"' not in line:
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get("metric") == "firstPassGreenRate" and r.get("eventId"):
                        _first_pass_seen.add(str(r["eventId"]))
            except OSError:
                pass
        _first_pass_ledger = cur
    return eid in _first_pass_seen


def _rollup_checks(rollup: Any) -> dict[str, str]:
    """Latest normalized state per check name from GitHub statusCheckRollup."""
    out: dict[str, str] = {}
    if not isinstance(rollup, list):
        return out
    for item in rollup:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("context") or "").strip()
        if not name:
            continue
        status = str(item.get("status") or "").upper()
        conclusion = str(item.get("conclusion") or item.get("state") or "").upper()
        if status and status != "COMPLETED":
            out[name] = "PENDING"
        elif conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            out[name] = "SUCCESS"
        elif conclusion in ("FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR", "STALE"):
            out[name] = "FAILURE"
        elif conclusion == "CANCELLED":
            out[name] = "CANCELLED"
        else:
            out[name] = "PENDING"
    return out


def emit_pr_observation(repo: str, pr: int, *, thread: str = "", episode_id: str = "", info: dict[str, Any] | None = None,
                        source: str = "GitHub") -> None:
    """Emit canonical PR link, first-pass green verdict (once per PR on first complete rollup), and green milestone."""
    if not repo or type(pr) is not int or pr <= 0:
        return
    repo_l = repo.lower()
    eid = f"{repo_l}#{pr}"
    info = info if isinstance(info, dict) else {}
    now = time.time()
    from . import store
    created_at = store.ts(info.get("createdAt")) or now
    head = str(info.get("headRefOid") or "")
    ep = episode_id or thread or eid
    emit_idempotent("pr", eid, created_at, source, repo=repo_l, pr=pr, thread=thread or None,
                    episodeId=ep, firstHead=head or None)
    checks = _rollup_checks(info.get("statusCheckRollup"))
    if not checks or not head:
        return
    states = set(checks.values())
    if "PENDING" in states or "CANCELLED" in states:
        return
    all_green = all(v == "SUCCESS" for v in checks.values())
    if all_green:
        emit_idempotent("green", f"{eid}:{head}", now, source, repo=repo_l, pr=pr, headSha=head,
                        thread=thread or None, episodeId=ep)
    if not _first_pass_recorded(eid):
        _first_pass_seen.add(eid)
        emit_idempotent("firstPassGreenRate", eid, now, source, repo=repo_l, pr=pr, headSha=head,
                        thread=thread or None, episodeId=ep, numerator=1 if all_green else 0, denominator=1,
                        required=sorted(checks), status="complete")


def emit_merge_and_allocations(repo: str, pr: int, *, thread: str = "", episode_id: str = "", commit: str = "",
                               merged_at: float | None = None, source: str = "GitHub") -> None:
    """Emit canonical merge event plus run and helper cost allocation rows (outside store.lock)."""
    if not repo or type(pr) is not int or pr <= 0:
        return
    repo_l = repo.lower()
    eid = f"{repo_l}#{pr}"
    at = float(merged_at) if isinstance(merged_at, (int, float)) and number(merged_at) else time.time()
    ep = episode_id or thread or eid
    emit_idempotent("merge", eid, at, source, repo=repo_l, pr=pr, commit=commit or None,
                    thread=thread or None, episodeId=ep, allocationComplete=bool(thread))
    if not thread:
        return
    try:
        from . import tokenstats, usage
        runs, _ = usage.load()
        resolved = usage.resolve_own_runs(runs)
        for rid, r in runs.items():
            if r.get("thread") != thread and r.get("budget_thread") != thread:
                continue
            r_end, r_start = r.get("end"), r.get("at")
            r_at = float(r_end) if isinstance(r_end, (int, float)) and number(r_end) else (
                float(r_start) if isinstance(r_start, (int, float)) and number(r_start) else None)
            if r_at is None or r_at > at + 60:
                continue
            _, use = resolved.get(rid, (None, None))
            usd: float | None = None
            price_source = "usage-ledger"
            if use:
                # A Codex or Antigravity model with no price of its own (a resumed Codex run's empty model key) is
                # priced at the engine's default model, so one such run no longer blanks the cohort's cost.
                priced_vals: list[float] = []
                has_unpriced = False
                for m, u in use.items():
                    if isinstance(u.get("usd"), (int, float)):
                        priced_vals.append(float(u["usd"]))
                    elif any(u.get(k) for k in ("in", "cw", "out", "cr")):
                        est, how = pricing.estimate_for(str(r.get("engine") or ""), str(m), *(int(u.get(k) or 0) for k in ("in", "cw", "out", "cr")))
                        if est is None:
                            has_unpriced = True
                        else:
                            priced_vals.append(est)
                            if how == pricing.FALLBACK_SOURCE:
                                price_source = "usage-ledger+" + how
                if priced_vals and not has_unpriced:
                    usd = round(sum(priced_vals), 6)
            elif isinstance(r.get("spend"), (int, float)):
                usd = round(float(r["spend"]), 6)
            elif r.get("engine") == "pi" and isinstance(r.get("cost"), (int, float)):
                usd = round(float(r["cost"]), 6)
            priced = usd is not None
            emit_idempotent(
                "allocation", f"{eid}:run:{rid}", min(r_at, at), "usage-ledger",
                repo=repo_l, pr=pr, thread=thread, episodeId=ep, callId=f"run:{rid}", weight=1.0,
                usd=usd, basis="api" if priced else "subscription_unpriced",
                priceSource=price_source if priced else "", engine=str(r.get("engine") or ""),
            )
        _, _, uses = tokenstats._ledger()
        for idx, c in enumerate(uses):
            if c.get("thread") != thread:
                continue
            c_raw = c.get("at")
            if not isinstance(c_raw, (int, float)) or not number(c_raw):
                continue
            c_at = float(c_raw)
            if c_at > at + 60:
                continue
            cid = str(c.get("callId") or f"helper-{idx}")
            c_spend = c.get("spend")
            c_usd = round(float(c_spend), 6) if isinstance(c_spend, (int, float)) else None
            priced = c_usd is not None
            emit_idempotent(
                "allocation", f"{eid}:call:{cid}", min(c_at, at), "usage-ledger",
                repo=repo_l, pr=pr, thread=thread, episodeId=ep, callId=f"call:{cid}", weight=1.0,
                usd=c_usd,
                basis="api" if priced else "subscription_unpriced",
                priceSource="usage-ledger" if priced else "", engine=str(c.get("engine") or ""),
            )
    except Exception:
        global lost
        lost += 1


def unique(rows: list[Row]) -> list[Row]:
    latest: dict[tuple[str, str], Row] = {}
    for r in rows:
        if (
            r.get("schema") != 2
            or not number(r.get("at"))
            or not number(r.get("observedAt"))
            or not all(isinstance(r.get(k), str) and r[k] for k in ("eventId", "metric", "source"))
        ):
            continue
        key = r["metric"], r["eventId"]
        if key not in latest or latest[key]["observedAt"] < r["observedAt"]:
            latest[key] = r
    return sorted(latest.values(), key=lambda r: r["at"])


def percentile(values: list[float], p: float) -> float | None:
    return sorted(values)[math.ceil(len(values) * p) - 1] if values else None


def union(spans: Iterable[tuple[float, float]]) -> float:
    end = total = 0.0
    for a, b in sorted(spans):
        total += max(0, b - max(a, end))
        end = max(end, b)
    return total


_CYCLE_STAGES = {
    "requestToReceived": ("requestedAt", "receivedAt"),
    "receivedToStart": ("receivedAt", "firstStartedAt"),
    "startToFirstPr": ("firstStartedAt", "firstPrAt"),
    "firstToLastPr": ("firstPrAt", "lastPrAt"),
    "lastPrToOutcome": ("lastPrAt", "terminalAt"),
    "endToEnd": ("requestedAt", "terminalAt"),
}
_CYCLE_TIERS = ("ultrafast", "priority", "normal")


def _distribution(values: list[float], total: int, *, invalid: int = 0) -> Row:
    return {"n": len(values), "unreported": total - len(values), "invalid": invalid,
            "median": median(values) if values else None, "p90": percentile(values, 0.9),
            "status": "measured" if values else "not measured"}


def _cycle_stages(threads: list[Row]) -> dict[str, Row]:
    from .status import lifecycle_timestamp

    result = {}
    for name, (start, end) in _CYCLE_STAGES.items():
        values = []
        invalid = 0
        for t in threads:
            a, b = lifecycle_timestamp(t.get(start)), lifecycle_timestamp(t.get(end))
            if a is not None and b is not None:
                if b < a:
                    invalid += 1
                else:
                    values.append((b - a) / 60)
        result[name] = _distribution(values, len(threads), invalid=invalid)
    return result


def _cycle_rows(paths: Iterable[Path], coverage: Row) -> Iterable[Row]:
    for path in paths:
        # A concurrent append can leave a partial last line. An offline snapshot uses the same reader.
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                if isinstance(row, dict):
                    yield row
                else:
                    coverage["invalidLines"] += 1


def _cycle_outcome(thread: Row) -> tuple[str, Any]:
    outcome = thread.get("outcome")
    if outcome is None:
        pr = thread.get("pr") or {}
        if pr.get("verified") is True and pr.get("state") == "MERGED":
            # Older bindings may have used poll time as mergedAt.
            return "merged", None
        if thread.get("status") == "done" or (pr.get("verified") is True and pr.get("state") == "CLOSED"):
            return "closed", None
        return "open", None
    fields = {"merged": "mergedAt", "rejected": "rejectedAt", "closed": "prClosedAt"}
    return outcome, thread.get(fields.get(outcome, "")) or (thread.get("closedAt") if outcome == "closed" else None)


def _run_burn(runs: list[Row], own: dict[str, tuple[float | None, Any]]) -> Row:
    from .status import lifecycle_timestamp

    observed = []
    for run in runs:
        start, end = lifecycle_timestamp(run.get("at")), lifecycle_timestamp(run.get("end"))
        tokens, _ = own[run["runId"]]
        if start is not None and end is not None and start < end and tokens is not None and number(tokens):
            observed.append((start, end, tokens, run.get("outcome") or "unreported"))
    active = sum((b - a) / 60 for a, b, _, _ in observed)
    tokens = sum(t for _, _, t, _ in observed)
    rates = [t * 60 / (b - a) for a, b, t, _ in observed]
    return {"starts": len(runs), "threads": len({r["thread"] for r in runs}),
            "tokens": tokens if observed else None, "activeMinutes": active if observed else None,
            "wallMinutes": union((a, b) for a, b, _, _ in observed) / 60 if observed else None,
            "outcomes": dict(Counter(outcome for _, _, _, outcome in observed)),
            "pooledTokensPerMinute": tokens / active if active else None,
            "pooledMinutesPerMillionTokens": active * 1_000_000 / tokens if tokens else None,
            "tokensPerMinute": _distribution(rates, len(runs)),
            "minutesPerMillionTokens": _distribution([1_000_000 / r for r in rates if r > 0], len(runs))}


def cycle_times(folder: Path, query: dict[str, list[str]] | None = None) -> Row:
    """Reduce a read-only SQLite snapshot and the two ledgers. Durations use minutes.

    Optional UTC from/to bounds select threads by request time, inclusive/exclusive.
    A cycle has a tier only when all its measured launch facts agree. Burn cohorts
    use the individual run's requested tier and triaged size, including failed runs.
    """
    from . import store, threads, usage
    from .db import SqliteBoardStore
    from .status import lifecycle_decision_source, lifecycle_timestamp

    query = query or {}
    bounds = []
    for key in ("from", "to"):
        raw = query.get(key, [])
        at = lifecycle_timestamp(raw[0]) if len(raw) == 1 else None
        if key in query and at is None:
            raise ValueError(f"{key} must be an ISO 8601 timestamp with a time zone")
        bounds.append(at)
    lo, hi = bounds
    if lo is not None and hi is not None and lo >= hi:
        raise ValueError("from must precede to")
    bodies = SqliteBoardStore.read_thread_bodies_readonly(folder / "board.db")
    if bodies is None:
        raise OSError("board.db unavailable")
    work = {}
    for tid, body in bodies:
        t = json.loads(body)
        if tid == "ORCH" or t.get("kind") in ("review", "probe"):
            continue
        at = lifecycle_timestamp(t.get("requestedAt"))
        if (lo is not None and (at is None or at < lo)) or (hi is not None and (at is None or at >= hi)):
            continue
        t["outcome"], t["terminalAt"] = _cycle_outcome(t)
        work[tid] = t

    ledger_path = folder / "usage.jsonl"
    decision_paths = store.log_files(folder)
    coverage = {"usageLedger": ledger_path.is_file(), "decisionLedger": bool(decision_paths), "invalidLines": 0}
    ledger: dict[str, Row] = {}
    started = set()
    if coverage["usageLedger"]:
        for row in _cycle_rows([ledger_path], coverage):
            if isinstance(row.get("run"), str) and usage.merge_row(ledger, row) and row.get("ev") == "start":
                started.add(row["run"])
    own = usage.resolve_own_runs(ledger)
    run_groups: dict[tuple[str, str], list[Row]] = defaultdict(list)
    thread_tiers: dict[str, set[str]] = defaultdict(set)
    for rid in sorted(started):
        run = ledger[rid]
        run_tid = run.get("thread")
        if not isinstance(run_tid, str):
            continue
        t = work.get(run_tid)
        if not t or run.get("kind") != "work" or (run.get("threadUuid") and run["threadUuid"] != t.get("uuid")):
            continue
        tier = run.get("service_tier")
        tier = tier if tier in _CYCLE_TIERS else "unreported"
        size = run.get("size")
        size = size if size in threads.SIZES and run.get("sizeSource") == "triage" else "unreported"
        thread_tiers[run_tid].add(tier)
        run_groups[tier, size].append(dict(run, runId=rid))

    thread_groups: dict[tuple[str, str], list[Row]] = defaultdict(list)
    points = {tid: dict(t.get("decisionPoints") or {}) for tid, t in work.items()}
    for tid, t in work.items():
        tiers = thread_tiers[tid]
        tier = "unreported" if not tiers or "unreported" in tiers else "mixed" if len(tiers) > 1 else next(iter(tiers))
        size = t.get("size") if t.get("size") in threads.SIZES else "unreported"
        thread_groups[tier, size].append(t)
    for index, row in enumerate(_cycle_rows(decision_paths, coverage)):
        decision_tid = row.get("thread")
        if isinstance(decision_tid, str) and decision_tid in points and lifecycle_decision_source(row) and lifecycle_timestamp(row.get("at")):
            key = row.get("pointId") or row.get("id") or f"ledger:{index}"
            points[decision_tid].setdefault(key, row)
    decisions: Counter[str] = Counter()
    for rows in points.values():
        decisions.update(row["source"] for row in rows.values())

    return {
        "version": 1, "from": lo, "to": hi, "durationUnit": "minutes", "tierSource": "requested",
        "tokenBasis": "run-owned tokens excluding cache reads", "coverage": coverage,
        "threads": len(work), "outcomes": dict(Counter(t["outcome"] for t in work.values())),
        "decisionPoints": dict(decisions), "stages": _cycle_stages(list(work.values())),
        "groups": [{"serviceTier": tier, "complexity": size,
                    "threads": len(thread_groups[tier, size]), "stages": _cycle_stages(thread_groups[tier, size]),
                    "burn": _run_burn(run_groups[tier, size], own)}
                   for tier, size in sorted(thread_groups.keys() | run_groups.keys())],
    }


def metric(lo: float, hi: float, unit: str, source: str, n: float, value: float | None, numerator: float | None = None, denominator: float | None = None, missing: float = 0, **extra: Any) -> Row:
    return {
        "from": lo,
        "to": hi,
        "unit": unit,
        "sourceVersion": source,
        "samples": n,
        "value": value,
        "numerator": numerator,
        "denominator": denominator,
        "coverage": {"missing": missing, "observed": n},
        "status": "unavailable" if value is None else "partial" if missing else "measured",
        **extra,
    }


def rate(lo: float, hi: float, source: str, num: float, den: float, missing: float = 0, unit: str = "fraction", **extra: Any) -> Row:
    return metric(lo, hi, unit, source, den, num / den if den else None, num, den, missing, **extra)


def audit(rows: list[Row], lo: float, hi: float) -> dict[str, Row]:
    result = {}
    for key in (*RATES, *SAMPLES):
        batch = [r for r in rows if r["metric"] == key and lo <= r["at"] < hi]
        ok = [r for r in batch if r.get("eligible") and r.get("status", "complete") == "complete"]
        if key in RATES:
            counts = [(r.get("numerator"), r.get("denominator")) for r in ok]
            pairs = [(a, b) for a, b in counts if type(a) is int and type(b) is int and 0 <= a <= b]
            excluded: Counter[str] = Counter()
            for r in batch:
                if isinstance(r.get("excluded"), dict):
                    excluded.update({k: v for k, v in r["excluded"].items() if type(v) is int and v >= 0})
            m = rate(
                lo, hi, "quality/v2", sum(a for a, b in pairs), sum(b for a, b in pairs), len(batch) - len(pairs), excluded=dict(excluded)
            )
        else:
            if key == "statsLatencyMs":
                ok = [r for r in ok if r.get("phase") == "warm"]
            fixture = ok[-1].get("fixture") if ok else None
            values = [r["value"] for r in ok if number(r.get("value")) and r.get("fixture") == fixture]
            kb = key == "ssePayloadKB"
            m = metric(
                lo,
                hi,
                "kB" if kb else "ms",
                "quality/v2",
                len(values),
                sum(values) / len(values) if kb and values else percentile(values, 0.5),
                missing=len(batch) - len(values),
                p95=percentile(values, 0.95),
                fixture=fixture,
            )
        m["sources"] = sorted({r["source"] for r in batch})
        m["observedAt"] = max((r["observedAt"] for r in batch), default=None)
        result[key] = m
    spans = []
    gaps = 0
    for r in rows:
        if r["metric"] != "ciRedMinutes":
            continue
        end = r.get("end")
        if end is None:
            end = r.get("lastObserved", r["observedAt"])
        if end is None or not number(end):
            continue
        a, b = max(lo, r["at"]), min(hi, end)
        if a < b:
            spans.append((a, b))
            gaps += int(r.get("gap") is True)
    result["ciRedMinutes"] = metric(
        lo,
        hi,
        "min",
        "required checks",
        len(spans),
        union(spans) / 60 if spans else None,
        missing=gaps,
    )
    return result


def _cost_cohort(rows: list[Row], costs: list[Row], weights: Counter[str], merges: dict[tuple[str, int], Row],
                 now: float) -> dict[str, Any]:
    mature = {k: r for k, r in merges.items() if r["at"] + DAY <= now}
    # A merge the board recorded itself carries no "hotfixThrough" at all: nothing writes one later, so it was watched
    # the whole time since the merge. An imported merge has the key (possibly empty) and states how far it was observed.
    covered = {k: r for k, r in mature.items()
               if "hotfixThrough" not in r
               or (number(r.get("hotfixThrough")) and r["hotfixThrough"] >= r["at"] + DAY)}
    hit = {
        (r["repo"], r["pr"])
        for r in rows
        if r["metric"] == "hotfix"
        and r.get("confirmed") is True
        and isinstance(r.get("repo"), str)
        and type(r.get("pr")) is int
        and (m := covered.get((r["repo"], r["pr"])))
        and m["at"] <= r["at"] < m["at"] + DAY
    }
    clean = len(covered) - len(hit)
    known = 0.0
    missing = len(mature) - len(covered)
    priced_allocs = 0
    unpriced_allocs = 0
    subscription_runs = 0
    for k, m in mature.items():
        lines = [r for r in costs if (r.get("repo"), r.get("pr")) == k and r["at"] <= m["at"]]
        if not lines or not m.get("allocationComplete"):
            missing += 1
        seen = set()
        for r in lines:
            call = r.get("callId")
            if r.get("basis") == "subscription_unpriced":
                subscription_runs += 1
                unpriced_allocs += 1
                missing += 1
                continue
            if (
                not call
                or call in seen
                or not number(r.get("usd"))
                or not number(r.get("weight"))
                or weights[call] > 1
                or r.get("basis") != "api"
                or not r.get("priceSource")
            ):
                unpriced_allocs += 1
                missing += 1
                continue
            seen.add(call)
            priced_allocs += 1
            known += r["usd"] * r["weight"]
    # Also compute known USD across ALL merges in window (including <24h pending merges) so live 24h merges stay visible.
    known_all = 0.0
    for k, m in merges.items():
        seen_all = set()
        for r in costs:
            if (r.get("repo"), r.get("pr")) != k or r["at"] > m["at"]:
                continue
            call = r.get("callId")
            if call and call not in seen_all and number(r.get("usd")) and number(r.get("weight")) and weights[call] <= 1 and r.get("basis") == "api" and r.get("priceSource"):
                seen_all.add(call)
                known_all += r["usd"] * r["weight"]
    return {
        "mature": mature,
        "covered": covered,
        "hit": hit,
        "clean": clean,
        "known": round(known, 6),
        "knownAll": round(known_all, 6),
        "missing": missing,
        "pricedAllocations": priced_allocs,
        "unpricedAllocations": unpriced_allocs,
        "subscriptionRuns": subscription_runs,
    }


def delivery(rows: list[Row], lo: float, hi: float, now: float) -> dict[str, Row]:
    """Impact is attributed to the original merge. A complete observation horizon is explicit."""
    result = {}
    merges = {
        (r["repo"], r["pr"]): r
        for r in rows
        if r["metric"] == "merge" and r.get("repo") and type(r.get("pr")) is int and lo <= r["at"] < hi
    }
    for key, days, impact in (("escapedDefectRate", 7, "defect"), ("revertOrHotfix24hRate", 1, "hotfix")):
        mature = {k: r for k, r in merges.items() if r["at"] + days * DAY <= now}
        covered = {k: r for k, r in mature.items() if number(r.get(impact + "Through")) and r[impact + "Through"] >= r["at"] + days * DAY}
        hit = {
            (r.get("repo"), r.get("pr"))
            for r in rows
            if r["metric"] == impact
            and r.get("confirmed") is True
            and (m := covered.get((r.get("repo"), r.get("pr"))))
            and m["at"] <= r["at"] < m["at"] + days * DAY
        }
        result[key] = rate(
            lo, hi, "linked PRs", len(hit), len(covered), len(merges) - len(covered), pending=len(merges) - len(mature), horizonDays=days
        )
    costs = [r for r in rows if r["metric"] == "allocation"]
    weights: Counter[str] = Counter()
    for r in costs:
        if r.get("callId") and number(r.get("weight")):
            weights[r["callId"]] += r["weight"]
    cohort = _cost_cohort(rows, costs, weights, merges, now)
    clean = cohort["clean"]
    known = cohort["known"]
    missing = cohort["missing"]
    mature = cohort["mature"]
    extra: dict[str, Any] = {
        "knownUSD": known,
        "knownUSDAllMerges": cohort["knownAll"],
        "knownCostPerCleanMergedPR": round(known / clean, 4) if clean and known > 0 else None,
        "knownCostPerMergedPR": round(cohort["knownAll"] / len(merges), 4) if merges and cohort["knownAll"] > 0 else None,
        "cleanMerges": clean,
        "matureMerges": len(mature),
        "totalMerges": len(merges),
        "pricedAllocations": cohort["pricedAllocations"],
        "unpricedAllocations": cohort["unpricedAllocations"],
        "subscriptionRuns": cohort["subscriptionRuns"],
        "pending": len(merges) - len(mature),
        "unassignedWeight": sum(max(0, 1 - v) for v in weights.values()),
    }
    # For 24h views where all in-window merges are <24h old (mathematically immature), also compute the shifted
    # mature cohort [lo - 24h, hi - 24h) so the UI can display a real mature figure instead of blank.
    if (hi - lo) <= DAY + 60 and not mature:
        shift_lo, shift_hi = lo - DAY, hi - DAY
        shifted_merges = {
            (r["repo"], r["pr"]): r
            for r in rows
            if r["metric"] == "merge" and r.get("repo") and type(r.get("pr")) is int and shift_lo <= r["at"] < shift_hi
        }
        if shifted_merges:
            sc = _cost_cohort(rows, costs, weights, shifted_merges, now)
            extra.update(
                matureCohortFrom=shift_lo,
                matureCohortTo=shift_hi,
                matureCohortCleanMerges=sc["clean"],
                matureCohortKnownUSD=sc["known"],
                matureCohortCostPerCleanMergedPR=round(sc["known"] / sc["clean"], 4) if sc["clean"] and sc["known"] > 0 else None,
            )
    result["costPerCleanMergedPR"] = metric(
        lo,
        hi,
        "USD",
        "API equivalent",
        len(mature),
        known / clean if clean and known > 0 else None,      # a lower bound while some run has no price: status "partial"
        known,
        clean,
        missing,
        **extra,
    )
    return result
