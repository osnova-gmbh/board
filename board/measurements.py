"""Versioned, content-free measurements. Legacy scalar samples stay in quality.summary."""

import json
import math
import queue
import re
import threading
import time
import uuid
from bisect import bisect_left
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Iterable
from pathlib import Path
from statistics import median
from typing import Any

from . import generations, pricing, quality
from . import engines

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

        def allocation(row: Row, use: dict[str, Row] | None) -> Row:
            engine = str(row.get("engine") or "")
            sources = {usage.price_source(engine, model, component) for model, component in (use or {}).items()}
            parts = usage.price_parts(row, use)
            fallback = sum(value for source, value in parts.items() if source in usage.FALLBACK_PRICES)
            amount = None if sources & (usage.FALLBACK_PRICES | {"unpriced", "partial"}) else usage.known_price(parts)
            return dict(usd=amount, basis="api" if amount is not None else "subscription_unpriced", engine=engine,
                        priceSource=" + ".join(sorted(sources or parts.keys())), fallbackUSD=fallback if sources & usage.FALLBACK_PRICES else None,
                        usageStatus="unreported" if usage.codex_unreported(row) or (not use and amount is None) else "reported")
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
            emit_idempotent(
                "allocation", f"{eid}:run:{rid}", min(r_at, at), "usage-ledger",
                repo=repo_l, pr=pr, thread=thread, episodeId=ep, callId=f"run:{rid}", weight=1.0,
                **allocation(r, use),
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
            emit_idempotent(
                "allocation", f"{eid}:call:{cid}", min(c_at, at), "usage-ledger",
                repo=repo_l, pr=pr, thread=thread, episodeId=ep, callId=f"call:{cid}", weight=1.0,
                **allocation(c, c.get("use")),
            )
    except Exception:
        global lost
        lost += 1


def merge_unique(latest: dict[tuple[str, str], Row], r: Row) -> None:
    """One observation into the latest observation of each (metric, eventId). The rule is the same whether the rows
    come one by one or already reduced per file (in file order): the most recent observation wins (a later one on a tie),
    and a green keeps the earliest time any observation gave it."""
    if (
        r.get("schema") != 2
        or not number(r.get("at"))
        or not number(r.get("observedAt"))
        or not all(isinstance(r.get(k), str) and r[k] for k in ("eventId", "metric", "source"))
    ):
        return
    key = r["metric"], r["eventId"]
    # Observations are appended in order, and two writes can share a clock tick.
    if key not in latest or latest[key]["observedAt"] <= r["observedAt"]:
        previous = latest.get(key)
        latest[key] = {**r, "at": min(previous["at"], r["at"])} if previous and r["metric"] == "green" else r
    elif r["metric"] == "green" and r["at"] < latest[key]["at"]:
        latest[key] = {**latest[key], "at": r["at"]}


def unique(rows: list[Row]) -> list[Row]:
    latest: dict[tuple[str, str], Row] = {}
    for r in rows:
        merge_unique(latest, r)
    return sorted(latest.values(), key=lambda r: r["at"])


def group_by_metric(rows: Iterable[Row]) -> dict[str, list[Row]]:
    """The rows grouped by their metric, each group in the rows' order: the readers below look at a few metrics of a
    ledger that holds hundreds of thousands of rows, so they read one group instead of scanning every row."""
    grouped: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        grouped[r["metric"]].append(r)
    return grouped


def _metric_rows(rows: list[Row], index: dict[str, list[Row]] | None, key: str) -> list[Row]:
    if index is not None:
        return index.get(key) or []
    return [r for r in rows if r["metric"] == key]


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
    "requestToStart": ("requestedAt", "firstStartedAt"),
    "queueWait": ("enqueuedAt", "firstStartedAt"),
    "startToFirstPr": ("firstStartedAt", "firstPrAt"),
    "startToLastPr": ("firstStartedAt", "lastPrAt"),
    "firstToLastPr": ("firstPrAt", "lastPrAt"),
    "lastPrToOutcome": ("lastPrAt", "terminalAt"),
    "endToEnd": ("requestedAt", "terminalAt"),
    "requestToFirstMerge": ("requestedAt", "firstMergedAt"),
    "requestToFinalMerge": ("requestedAt", "mergedAt"),
    "requestToPrClose": ("requestedAt", "prClosedAt"),
    "requestToAcceptance": ("requestedAt", "acceptedAt"),
    "mergeToAcceptance": ("mergedAt", "acceptedAt"),
}
_CYCLE_TIERS = ("ultrafast", "priority", "normal")
_TOKEN_COMPONENTS = {"freshInput": "in", "cacheWrites": "cw", "output": "out", "cacheReads": "cr", "reasoning": "re"}
_RUN_STRATA = ("engine", "model", "effort", "where")
_CYCLE_FILTERS = ("tier", "size", "engine", "model", "effort", "where", "kind", "outcome")
_CENSORED_FIELDS = {
    "process-started": ("firstStartedAt",), "enqueued": ("enqueuedAt",),
    "pr-created": ("firstPrAt", "lastPrAt"), "pr-merged": ("firstMergedAt", "mergedAt", "terminalAt"),
    "pr-closed": ("prClosedAt", "terminalAt"), "closed": ("terminalAt",), "rejected": ("terminalAt",),
    "accepted": ("acceptedAt",),
}


def _distribution(values: list[float], total: int, *, invalid: int = 0) -> Row:
    return {"n": len(values), "unreported": total - len(values), "invalid": invalid,
            "median": median(values) if values else None, "p90": percentile(values, 0.9),
            "status": "measured" if values else "not measured"}


def _cycle_stages(threads: list[Row], endpoint: str | None = None) -> dict[str, Row]:
    from .status import lifecycle_timestamp

    result = {}
    for name, (start, end) in _CYCLE_STAGES.items():
        if endpoint and name != endpoint:
            continue
        values = []
        invalid = pending = censored = 0
        for t in threads:
            a, b = lifecycle_timestamp(t.get(start)), lifecycle_timestamp(t.get(end))
            if a is not None and b is not None:
                if b < a:
                    invalid += 1
                else:
                    values.append((b - a) / 60)
            elif a is not None and b is None and end in t.get("censoredFields", ()):
                censored += 1
            elif a is not None and b is None and t["outcome"] == "open":
                pending += 1
        result[name] = {**_distribution(values, len(threads), invalid=invalid), "pending": pending,
                        "censored": censored, "missing": len(threads) - len(values) - invalid - pending - censored,
                        "sufficientForDistribution": len(values) > 1}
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
    if outcome == "open" and thread.get("status") == "done":
        # Closed by a path that recorded no end time: the end is unreported, not open.
        return "closed", None
    fields = {"merged": "mergedAt", "rejected": "rejectedAt", "closed": "prClosedAt"}
    return outcome, thread.get(fields.get(outcome, "")) or (thread.get("closedAt") if outcome == "closed" else None)


def _cycle_episodes(bodies: list[tuple[str, Any]], events: list[Row], as_of: float | None) -> dict[tuple[str, str], Row]:
    """Reduce only explicit, episode-linked times. Old rows remain valid without the event table.
    bodies: (thread id, its JSON text or the dict already parsed from it)."""
    threads = {tid: json.loads(body) if isinstance(body, str) else body for tid, body in bodies}
    current = {tid: t.get("episodeId") or tid for tid, t in threads.items()}
    episodes: dict[tuple[str, str], Row] = {}
    for tid, t in threads.items():
        episode = current[tid]
        if episode == tid:
            episodes[tid, episode] = dict(t)
        else:
            # The legacy thread object may still have the original request/start
            # even after a reopen. Use episode evidence for subsequent cycles.
            episodes[tid, episode] = {"uuid": t.get("uuid")}
    grouped: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for event in events:
        if event["display_id"] in threads:
            grouped[event["display_id"], event["episode_id"]].append(event)
    for (tid, episode), facts in grouped.items():
        t = episodes.setdefault((tid, episode), {"uuid": threads[tid].get("uuid")})
        valid = [e for e in facts if as_of is None or (e["occurred_at"] or e["observed_at"]) <= as_of]
        if as_of is not None:
            t["censoredFields"] = {field for e in facts if (e["occurred_at"] or e["observed_at"]) > as_of
                                   for field in _CENSORED_FIELDS.get(e["kind"], ())}
        request = min((e for e in valid if e["kind"] == "requested"), key=lambda e: e["occurred_at"], default=None)
        if request:
            for kind in ("requested", "received", "scheduled", "released", "enqueued"):
                times = [e["occurred_at"] for e in valid if e["kind"] == kind and e["message_id"] == request["message_id"]]
                if times:
                    t[kind + "At"] = min(times)
        starts = [e["occurred_at"] for e in valid if e["kind"] == "process-started"
                  and json.loads(e["evidence_json"]).get("kind") == "work"]
        if starts:
            t["firstStartedAt"] = min(starts)
        for kind in ("accepted", "closed", "rejected"):
            times = [e["occurred_at"] for e in valid if e["kind"] == kind]
            if times:
                t[kind + "At"] = max(times)
        prs: dict[str, Row] = defaultdict(dict)
        for e in valid:
            if (ref := e["pr_ref"]) is None:
                continue
            stamp = e["occurred_at"]
            state = json.loads(e["evidence_json"]).get("state")
            pr = prs[ref]
            phase = ""
            if e["kind"] == "pr-created":
                pr["createdAt"] = stamp
            elif e["kind"] == "pr-merged":
                pr["mergedAt"] = stamp
            elif e["kind"] == "pr-closed":
                pr["closedAt"] = stamp
                phase = "CLOSED"
            elif e["kind"] in ("pr-reopened", "pr-reopen-observed"):
                phase = "OPEN"
            elif e["kind"] == "pr-observed":
                phase = state
            phase_at = stamp or e["observed_at"]
            if phase and phase_at >= pr.get("phaseAt", 0):
                pr.update(state=phase, phaseAt=phase_at)
        if prs:
            dates = [p["createdAt"] for p in prs.values() if p.get("createdAt") is not None]
            if len(dates) == len(prs):
                t["firstPrAt"], t["lastPrAt"] = min(dates), max(dates)
            if merges := [p["mergedAt"] for p in prs.values() if p.get("mergedAt")]:
                t["firstMergedAt"] = min(merges)
            latest = max(prs.values(), key=lambda p: p.get("createdAt", 0)) if len(prs) == 1 or len(dates) == len(prs) else {}
            t.update(mergedAt=latest.get("mergedAt"), prClosedAt=latest.get("closedAt") if latest.get("state") == "CLOSED" else None)
            t["outcome"] = ("merged" if latest.get("mergedAt") or latest.get("state") == "MERGED" else
                            "rejected" if t.get("rejectedAt") else
                            "closed" if t.get("closedAt") or latest.get("state") == "CLOSED" else "open")
        elif episode != tid or episode != current[tid]:
            t["outcome"] = "rejected" if t.get("rejectedAt") else "closed" if t.get("closedAt") else "open"
    for (tid, episode), t in episodes.items():
        owner = threads[tid]
        t["cycleKind"] = "orchestrator" if tid in ("ORCH", "SUPER") else owner.get("kind") or "work"   # config.ORCH_LIKE
        t["episodeOpenedAt"] = owner.get("created") if episode == tid else next(
            (e["occurred_at"] for e in grouped.get((tid, episode), ()) if e["kind"] == "reopened"), None)
        # A current, unstarted thread can still be grouped by its explicit triage.
        if episode == current[tid]:
            for size_field in ("size", "sizeEstimate"):
                if size_field in owner:
                    t[size_field] = owner[size_field]
    return episodes


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == Path(b).resolve()
    except OSError:
        return False


def _saved_requested_tier(folder: Path, run: Row, run_id: str) -> str:
    """Only a launch's own saved configuration can fill a historical tier gap."""
    tid = run.get("thread")
    if run.get("engine") != engines.CODEX or run.get("where") != "local" or not isinstance(tid, str):
        return ""
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", tid) or not re.fullmatch(r"[0-9a-f]{8}", run_id):
        return ""
    try:
        cfg = json.loads((folder / "runs" / f"{tid}-{run_id}" / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    tier = cfg.get("tier") if isinstance(cfg, dict) and "tier" in cfg else None
    return "normal" if tier == "" else str(tier) if tier in _CYCLE_TIERS else ""


def _burn_rates(samples: list[tuple[float, float, float]], total: int) -> Row:
    active = sum((b - a) / 60 for a, b, _ in samples)
    wall = union((a, b) for a, b, _ in samples) / 60
    tokens = sum(t for _, _, t in samples)
    rates = [t * 60 / (b - a) for a, b, t in samples]
    return {"tokens": tokens if samples else None, "activeMinutes": active if samples else None,
            "wallMinutes": wall if samples else None,
            "pooledTokensPerMinute": tokens / active if active else None,
            "pooledMinutesPerMillionTokens": active * 1_000_000 / tokens if tokens else None,
            "parallelThroughputTokensPerMinute": tokens / wall if wall else None,
            "parallelThroughputMinutesPerMillionTokens": wall * 1_000_000 / tokens if tokens else None,
            "tokensPerMinute": _distribution(rates, total),
            "minutesPerMillionTokens": _distribution([1_000_000 / r for r in rates if r > 0], total)}


def _run_burn(runs: list[Row], own: dict[str, tuple[float | None, Any]]) -> Row:
    from .status import lifecycle_timestamp

    samples: list[tuple[float, float, float]] = []
    with_reads: list[tuple[float, float, float]] = []
    components: dict[str, list[float]] = {name: [] for name in _TOKEN_COMPONENTS}
    exclusions: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    measured_threads = set()
    completions = 0
    for run in runs:
        start, end = lifecycle_timestamp(run.get("at")), lifecycle_timestamp(run.get("end"))
        completions += end is not None
        tokens, use = own[run["runId"]]
        if end is None:
            exclusions["endUnreported"] += 1
        elif start is None or start >= end:
            exclusions["invalidDuration"] += 1
        elif tokens is None or not number(tokens):
            exclusions["tokensUnreported"] += 1
        else:
            samples.append((start, end, tokens))
            measured_threads.add(run["thread"])
            outcomes[run.get("outcome") or "unreported"] += 1
            reported = {}
            for name, key in _TOKEN_COMPONENTS.items():
                if use and all(isinstance(part, dict) and number(part.get(key)) for part in use.values()):
                    reported[name] = sum(part[key] for part in use.values())
                    components[name].append(reported[name])
            if "cacheReads" in reported:
                with_reads.append((start, end, tokens + reported["cacheReads"]))
    total = len(runs)
    return {"starts": total, "completions": completions, "measuredRuns": len(samples),
            "threads": len({r["thread"] for r in runs}), "measuredThreads": len(measured_threads),
            "exclusions": dict(exclusions), "outcomes": dict(outcomes),
            "components": {name: {"tokens": sum(values) if values else None, "n": len(values),
                                  "unreported": total - len(values)}
                           for name, values in components.items()},
            **_burn_rates(samples, total), "includingCacheReads": _burn_rates(with_reads, total)}


def _burn_strata(runs: list[Row], own: dict[str, tuple[float | None, Any]]) -> list[Row]:
    groups: dict[tuple[str, ...], list[Row]] = defaultdict(list)
    for run in runs:
        groups[tuple(str(run.get(field) or "unreported") for field in _RUN_STRATA)].append(run)
    return [{**dict(zip(_RUN_STRATA, key, strict=True)), "burn": _run_burn(rows, own)}
            for key, rows in sorted(groups.items())]


_CYCLE_CACHE_MAX = 8
_cycle_cache: "OrderedDict[Any, Row]" = OrderedDict()
_cycle_cache_lock = threading.Lock()


def _file_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_size, st.st_mtime_ns
    except OSError:
        return -1, -1


def _cycle_key(folder: Path, query: dict[str, list[str]], database: Path | None) -> Any:
    """Everything a report reads, by size and time: the database (and its write-ahead log), the run ledger, every
    decision log file and the saved launch configurations' folder; and the question, normalized."""
    from . import store

    db = Path(database or folder / "board.db")
    try:
        db = db.resolve()
    except OSError:
        pass
    params = tuple(sorted((str(k), tuple(str(x) for x in v)) for k, v in query.items()))
    wal = _file_sig(db.with_name(db.name + "-wal"))
    wal = wal if wal[0] > 0 else (0, 0)       # an empty log (a reader opened it, a checkpoint emptied it) holds nothing
    return (str(db), _file_sig(db), wal, str(folder), _file_sig(folder / "usage.jsonl"),
            tuple((str(p), *_file_sig(p)) for p in store.log_files(folder)), _file_sig(folder / "runs"), params)


def cycle_times(folder: Path, query: dict[str, list[str]] | None = None, database: Path | None = None) -> Row:
    """The cycle-time report (_cycle_times), kept for as long as none of the files it reads changed: a repeated
    request answers from memory instead of reading the database and both ledgers again. A reconciling request,
    which compares against the database's own projection, is always computed afresh."""
    query = query or {}
    if query.get("reconcile") == ["true"]:
        return _cycle_times(folder, query, database)
    key = _cycle_key(folder, query, database)
    with _cycle_cache_lock:
        hit = _cycle_cache.get(key)
        if hit is not None:
            _cycle_cache.move_to_end(key)
            return hit
    report = _cycle_times(folder, query, database)
    if key == _cycle_key(folder, query, database):      # nothing changed while it was read
        with _cycle_cache_lock:
            _cycle_cache[key] = report
            while len(_cycle_cache) > _CYCLE_CACHE_MAX:
                _cycle_cache.popitem(last=False)
    return report


def clear_cycle_cache() -> None:
    with _cycle_cache_lock:
        _cycle_cache.clear()


def _cycle_times(folder: Path, query: dict[str, list[str]] | None = None, database: Path | None = None) -> Row:
    """Reduce a read-only SQLite snapshot and the two ledgers. Durations use minutes.

    ``database`` overrides ``folder / "board.db"``, for example with a private copy.
    Optional UTC from/to bounds select threads by request time, inclusive/exclusive.
    A cycle has a tier only when all its measured launch facts agree. Burn cohorts
    use the individual run's requested tier and triaged size, including failed runs.
    """
    from . import store, threads, usage
    from .db import SqliteBoardStore
    from .status import lifecycle_decision_source, lifecycle_timestamp

    query = query or {}
    bounds = []
    for bound in ("from", "to", "asOf"):
        raw = query.get(bound, [])
        at = lifecycle_timestamp(raw[0]) if len(raw) == 1 else None
        if bound in query and at is None:
            raise ValueError(f"{bound} must be an ISO 8601 timestamp with a time zone")
        bounds.append(at)
    lo, hi, as_of = bounds
    if lo is not None and hi is not None and lo >= hi:
        raise ValueError("from must precede to")
    endpoint = query["endpoint"][0] if query.get("endpoint") else None
    tier_source = (query.get("tierSource") or ["requested"])[0]
    if endpoint is not None and endpoint not in _CYCLE_STAGES:
        raise ValueError("unknown cycle endpoint")
    if tier_source not in ("requested", "served"):
        raise ValueError("tierSource must be requested or served")
    filters = {field: list(dict.fromkeys(query[field])) for field in _CYCLE_FILTERS if query.get(field)}
    permitted = {"tier": {*_CYCLE_TIERS, "unreported", "mixed"},
                 "size": {*threads.SIZES, *(f"estimated-{size}" for size in threads.SIZES), "unreported", "mixed"},
                 "kind": {"work", "orchestrator", "review", "probe", "compact"},
                 "outcome": {"open", "closed", "merged", "rejected", "unreported"}}
    for field, values in permitted.items():
        if set(filters.get(field, ())) - values:
            raise ValueError(f"unknown {field}")
    kinds = filters.get("kind", ["work"])
    reconcile = query.get("reconcile") == ["true"]
    snapshot = SqliteBoardStore.lifecycle_snapshot(database or folder / "board.db", reconcile=reconcile)
    if snapshot is None:
        raise OSError("board.db unavailable")
    raw_bodies, lifecycle_events, reconciliation = snapshot
    bodies = [(tid, json.loads(body)) for tid, body in raw_bodies]       # parsed once, read twice
    work: dict[tuple[str, str], Row] = {}
    all_episodes = _cycle_episodes(bodies, lifecycle_events, as_of)
    # Episode boundaries attribute legacy ledger decisions that carry no episode link.
    openings: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for (tid, episode), t in all_episodes.items():
        opened = float("-inf") if episode == tid else lifecycle_timestamp(t.get("episodeOpenedAt"))
        if opened is not None:
            openings[tid].append((opened, episode))
    for episode_key, t in all_episodes.items():
        if t["cycleKind"] not in kinds:
            continue
        at = lifecycle_timestamp(t.get("requestedAt"))
        if (lo is not None and (at is None or at < lo)) or (hi is not None and (at is None or at >= hi)):
            continue
        t["outcome"], t["terminalAt"] = _cycle_outcome(t)
        if as_of is not None:
            if t["outcome"] != "open" and t["terminalAt"] is None:
                t["outcome"] = "unreported"
            opened = lifecycle_timestamp(t.get("episodeOpenedAt"))
            if (at is not None and at > as_of) or (opened is not None and opened > as_of):
                continue
            for field in {field for pair in _CYCLE_STAGES.values() for field in pair}:
                stamp = lifecycle_timestamp(t.get(field))
                if stamp is not None and stamp > as_of:
                    t[field] = None
                    t.setdefault("censoredFields", set()).add(field)
                    if field == "terminalAt":
                        t["outcome"] = "open"
        if "outcome" in filters and t["outcome"] not in filters["outcome"]:
            continue
        work[episode_key] = t

    ledger_path = folder / "usage.jsonl"
    decision_paths = store.log_files(folder)
    coverage = {"usageLedger": ledger_path.is_file(), "decisionLedger": bool(decision_paths), "invalidLines": 0}
    ledger: dict[str, Row] = {}
    started: set[str] = set()
    live_ledger = as_of is None and not reconcile and _same_path(ledger_path, usage.LEDGER)
    if coverage["usageLedger"] and live_ledger:
        # the board's own ledger: its runs are already merged in memory and read on from where they stopped
        ledger, started, invalid = usage.started_runs()
        coverage["invalidLines"] += invalid
    elif coverage["usageLedger"]:
        for row in _cycle_rows([ledger_path], coverage):
            when = lifecycle_timestamp(row.get("end") or row.get("at"))
            if as_of is not None and when is not None and when > as_of:
                continue
            if isinstance(row.get("run"), str) and usage.merge_row(ledger, row) and row.get("ev") == "start":
                started.add(row["run"])
    own = usage.resolve_own_runs(ledger)
    run_groups: dict[tuple[str, str, str, bool], list[Row]] = defaultdict(list)
    thread_runs: dict[tuple[str, str], list[Row]] = defaultdict(list)
    exclusions: Counter[str] = Counter()
    for rid in sorted(started):
        run = ledger[rid]
        ledger_tid = run.get("thread")
        run_tid = run.get("threadDisplayId") or ("ORCH" if ledger_tid == "ORCH_intake" else ledger_tid)
        if not isinstance(run_tid, str):
            continue
        ep = run.get("episodeId")
        launch_episode = run_tid, str(ep if ep and ep != ledger_tid else run_tid)
        matched = work.get(launch_episode)
        if run.get("kind") not in kinds:
            continue
        if not matched or (run.get("threadUuid") and run["threadUuid"] != matched.get("uuid")):
            exclusions["outsideSelectedThreads"] += 1
            continue
        if tier_source == "requested":
            tier = run.get("serviceTier") or run.get("service_tier") or _saved_requested_tier(folder, run, rid)
        else:
            tier = run.get("servedServiceTier") or run.get("served_service_tier")
        tier = tier if tier in _CYCLE_TIERS else "unreported"
        size = run.get("size")
        size = (size if run.get("sizeSource") == "triage" else f"estimated-{size}") if size in threads.SIZES else "unreported"
        run = dict(run, runId=rid, thread=run_tid, cycleTier=tier, cycleSize=size)
        thread_runs[launch_episode].append(run)
        if ("tier" in filters and tier not in filters["tier"]) or ("size" in filters and size not in filters["size"]):
            exclusions["filteredLaunch"] += 1
        elif any(field in filters and (run.get(field) or "unreported") not in filters[field] for field in _RUN_STRATA):
            exclusions["filteredLaunch"] += 1
        else:
            run_groups[tier, size, run["kind"], launch_episode[1] != run_tid].append(run)

    thread_groups: dict[tuple[str, str, str, bool], list[Row]] = defaultdict(list)
    selected: dict[tuple[str, str], Row] = {}
    for (tid, episode), t in work.items():
        launches = thread_runs[tid, episode]
        tiers = {r["cycleTier"] for r in launches}
        tier = "unreported" if not tiers or "unreported" in tiers else "mixed" if len(tiers) > 1 else next(iter(tiers))
        sizes = {r["cycleSize"] for r in launches}
        size = next(iter(sizes)) if len(sizes) == 1 else "mixed" if sizes else (
            str(t["size"]) if t.get("size") in threads.SIZES else
            f"estimated-{t['sizeEstimate']}" if t.get("sizeEstimate") in threads.SIZES else "unreported")
        if ("tier" in filters and tier not in filters["tier"]) or ("size" in filters and size not in filters["size"]):
            continue
        if any(field in filters and ({r.get(field) or "unreported" for r in launches} or {"unreported"}).difference(filters[field])
               for field in _RUN_STRATA):
            continue
        selected[tid, episode] = t
        t["cycleThread"] = tid
        thread_groups[tier, size, t["cycleKind"], episode != tid].append(t)
    # Explicit tier and complexity selections receive empty rows. The default only
    # displays cohorts supported by launch or thread evidence.
    if "tier" in filters and "size" in filters:
        for tier in filters["tier"]:
            for size in filters["size"]:
                for kind in kinds:
                    if not any(k[:3] == (tier, size, kind) for k in thread_groups.keys() | run_groups.keys()):
                        thread_groups[tier, size, kind, False] = []
    points: dict[str, dict[str, Row]] = {tid: {} for tid, _ in selected}
    for (tid, episode), t in selected.items():
        points[tid].update({k: p for k, p in (t.get("decisionPoints") or {}).items() if (p.get("episodeId") or tid) == episode})
    for e in lifecycle_events:
        if e["kind"] == "decided" and (e["display_id"], e["episode_id"]) in selected:
            detail = json.loads(e["evidence_json"])
            points[e["display_id"]][e["decision_id"]] = {"source": detail["source"], "at": e["occurred_at"]}
    # A decision linked to one episode never counts toward another episode of the same thread.
    claimed: dict[str, dict[str, str]] = defaultdict(dict)
    for tid, body in bodies:
        for key, point in (body.get("decisionPoints") or {}).items():
            if isinstance(point, dict):
                claimed[tid][key] = str(point.get("episodeId") or tid)
    for e in lifecycle_events:
        if e["kind"] == "decided" and e["decision_id"]:
            claimed[e["display_id"]].setdefault(e["decision_id"], e["episode_id"])
    for index, row in enumerate(_cycle_rows(decision_paths, coverage)):
        decision_tid = row.get("thread")
        at = lifecycle_timestamp(row.get("at"))
        if not (isinstance(decision_tid, str) and decision_tid in points and lifecycle_decision_source(row) and at is not None):
            continue
        key = row.get("pointId") or row.get("id") or f"ledger:{index}"
        owner = claimed[decision_tid].get(key) or max(
            (o for o in openings[decision_tid] if o[0] <= at), default=(None, decision_tid))[1]
        if (decision_tid, owner) in selected:
            points[decision_tid].setdefault(key, row)
    decisions: Counter[str] = Counter()
    for rows in points.values():
        decisions.update(row["source"] for row in rows.values()
                         if as_of is None or ((at := lifecycle_timestamp(row.get("at"))) is not None and at <= as_of))

    if reconcile:
        quality_path = folder / "quality.jsonl"
        quality_counts = Counter(row["metric"] for row in _cycle_rows([quality_path] if quality_path.is_file() else [], coverage)
                                 if row.get("metric") in ("pr", "merge", "prClosed"))
        projected = {(e["run_id"], e["kind"]): e["occurred_at"] for e in lifecycle_events if e["run_id"]}
        reconciliation.update(
            events=dict(Counter(e["kind"] for e in lifecycle_events)),
            runStarts=len(started),
            runEnds=sum("end" in ledger[r] for r in started),
            runStartsWithoutEvent=sum((r, "process-started") not in projected for r in started),
            runTimestampConflicts=sum(
                projected[r, kind] != lifecycle_timestamp(ledger[r].get(field))
                for r in started for kind, field in (("process-started", "at"), ("ended", "end"))
                if (r, kind) in projected and field in ledger[r]
            ),
            deliveryObservations=dict(quality_counts),
        )
    return {
        "version": 1, "from": lo, "to": hi, "asOf": as_of, "durationUnit": "minutes", "tierSource": tier_source,
        "filters": {**filters, "kind": kinds}, "exclusions": dict(exclusions),
        "tokenBasis": "run-owned tokens excluding cache reads", "coverage": coverage,
        "threads": len({tid for tid, _ in selected}), "episodes": len(selected),
        "outcomes": dict(Counter(t["outcome"] for t in selected.values())),
        "decisionPoints": dict(decisions), "stages": _cycle_stages(list(selected.values()), endpoint),
        "groups": [{"serviceTier": key[0], "complexity": key[1], "kind": key[2], "reopened": key[3],
                    "threads": len({t["cycleThread"] for t in thread_groups[key]}), "episodes": len(thread_groups[key]),
                    "stages": _cycle_stages(thread_groups[key], endpoint),
                    "burn": _run_burn(run_groups[key], own), "strata": _burn_strata(run_groups[key], own)}
                   for key in sorted(thread_groups.keys() | run_groups.keys())],
        **({"reconciliation": reconciliation} if reconcile else {}),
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


def _at(r: Row) -> Any:
    return r["at"]


def window_of(group: list[Row], lo: float, hi: float, ordered: bool = False) -> list[Row]:
    """The rows of [lo, hi): by bisection when the group is in time order, else by a scan."""
    if ordered:
        return group[bisect_left(group, lo, key=_at):bisect_left(group, hi, key=_at)]
    return [r for r in group if lo <= r["at"] < hi]


def audit(rows: list[Row], lo: float, hi: float, by_metric: dict[str, list[Row]] | None = None,
          ordered: bool = False) -> dict[str, Row]:
    """by_metric: the same rows grouped by metric (group_by_metric()), when the caller already has them; ordered: the
    rows are in time order (measurements.unique sorts them), so a window is read by bisection."""
    index = by_metric if by_metric is not None else group_by_metric(rows)
    result = {}
    for key in (*RATES, *SAMPLES):
        batch = window_of(index.get(key) or [], lo, hi, ordered)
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
    for r in index.get("ciRedMinutes") or ():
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


def _costs_by_pr(costs: list[Row]) -> dict[Any, list[Row]]:
    """The allocation rows by (repo, pr), each list in the rows' order."""
    grouped: dict[Any, list[Row]] = defaultdict(list)
    for r in costs:
        try:
            grouped[r.get("repo"), r.get("pr")].append(r)
        except TypeError:            # an unhashable repo or pr can't equal a merge's key
            continue
    return grouped


def _cost_cohort(rows: list[Row], costs: list[Row], weights: Counter[str], merges: dict[tuple[str, int], Row],
                 now: float, by_pr: dict[Any, list[Row]] | None = None, checked: dict[int, bool] | None = None) -> dict[str, Any]:
    """rows: the measurements (only the hotfix rows are read); by_pr: costs grouped by _costs_by_pr, when at hand;
    checked: whether each allocation (by id) is a valid priced share, kept by the caller across windows (it depends
    only on the allocation and the weights, never on the window)."""
    by_pr = _costs_by_pr(costs) if by_pr is None else by_pr
    mature = {k: r for k, r in merges.items() if r["at"] + DAY <= now}
    covered = {k: r for k, r in mature.items()
               if number(r.get("hotfixThrough")) and r["hotfixThrough"] >= r["at"] + DAY}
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
    fallback = 0.0
    clean_known = 0.0

    seen_valid = checked if checked is not None else {}

    def valid(r: Row) -> bool:
        hit = seen_valid.get(id(r))
        if hit is None:
            hit = seen_valid[id(r)] = check(r)
        return hit

    def check(r: Row) -> bool:
        return (bool(r.get("callId")) and number(r.get("usd")) and number(r.get("weight")) and r["weight"] > 0
                and math.isclose(weights[r["callId"]], 1) and r.get("basis") == "api" and bool(r.get("priceSource"))
                and "fallback" not in r["priceSource"] and pricing.FALLBACK_SOURCE not in r["priceSource"]
                and (r.get("engine") != engines.CODEX or r["priceSource"] != "usage-ledger"))
    for k, m in mature.items():
        lines = [r for r in by_pr.get(k, ()) if r["at"] <= m["at"]]
        if not lines or not m.get("allocationComplete"):
            missing += 1
        seen = set()
        for r in lines:
            call = r.get("callId")
            if number(r.get("fallbackUSD")):
                fallback += r["fallbackUSD"]
            elif number(r.get("usd")) and r.get("engine") == engines.CODEX and (
                    r.get("priceSource") == "usage-ledger" or pricing.FALLBACK_SOURCE in (r.get("priceSource") or "")):
                fallback += r["usd"]
            if r.get("basis") == "subscription_unpriced":
                subscription_runs += 1
                unpriced_allocs += 1
                missing += 1
                continue
            if call in seen or not valid(r):
                unpriced_allocs += 1
                missing += 1
                continue
            seen.add(call)
            priced_allocs += 1
            known += r["usd"] * r["weight"]
            if k in covered and k not in hit:
                clean_known += r["usd"] * r["weight"]
    # Also compute known USD across ALL merges in window (including <24h pending merges) so live 24h merges stay visible.
    known_all = 0.0
    for k, m in merges.items():
        seen_all = set()
        for r in by_pr.get(k, ()):
            if r["at"] > m["at"]:
                continue
            call = r.get("callId")
            if call not in seen_all and valid(r):
                seen_all.add(call)
                known_all += r["usd"] * r["weight"]
    return {
        "mature": mature,
        "covered": covered,
        "hit": hit,
        "clean": clean,
        "known": round(known, 6),
        "knownAll": round(known_all, 6),
        "fallback": round(fallback, 6),
        "cleanKnown": round(clean_known, 6),
        "missing": missing,
        "pricedAllocations": priced_allocs,
        "unpricedAllocations": unpriced_allocs,
        "subscriptionRuns": subscription_runs,
    }


def build_cost_index(costs: list[Row]) -> tuple[Counter[str], dict[Any, list[Row]], dict[int, bool]]:
    """(the weight allocated to each call, the allocations by (repo, pr), each allocation's validity once checked): the
    same for every window of a snapshot."""
    weights: Counter[str] = Counter()
    for r in costs:
        if r.get("callId") and number(r.get("weight")):
            weights[r["callId"]] += r["weight"]
    return weights, _costs_by_pr(costs), {}


def delivery(rows: list[Row], lo: float, hi: float, now: float, by_metric: dict[str, list[Row]] | None = None,
             cost_index: tuple[Counter[str], dict[Any, list[Row]], dict[int, bool]] | None = None) -> dict[str, Row]:
    """Impact is attributed to the original merge. A complete observation horizon is explicit.
    by_metric: the same rows grouped by metric (group_by_metric()), when the caller already has them."""
    result = {}
    merge_rows = _metric_rows(rows, by_metric, "merge")
    merges = {
        (r["repo"], r["pr"]): r
        for r in merge_rows
        if r.get("repo") and type(r.get("pr")) is int and lo <= r["at"] < hi
    }
    for key, days, impact in (("escapedDefectRate", 7, "defect"), ("revertOrHotfix24hRate", 1, "hotfix")):
        mature = {k: r for k, r in merges.items() if r["at"] + days * DAY <= now}
        covered = {k: r for k, r in mature.items() if number(r.get(impact + "Through")) and r[impact + "Through"] >= r["at"] + days * DAY}
        hit = {
            (r.get("repo"), r.get("pr"))
            for r in _metric_rows(rows, by_metric, impact)
            if r.get("confirmed") is True
            and (m := covered.get((r.get("repo"), r.get("pr"))))
            and m["at"] <= r["at"] < m["at"] + days * DAY
        }
        result[key] = rate(
            lo, hi, "linked PRs", len(hit), len(covered), len(merges) - len(covered), pending=len(merges) - len(mature), horizonDays=days
        )
    costs = _metric_rows(rows, by_metric, "allocation")
    hotfixes = _metric_rows(rows, by_metric, "hotfix")
    weights, by_pr, checked = cost_index if cost_index is not None else build_cost_index(costs)
    cohort = _cost_cohort(hotfixes, costs, weights, merges, now, by_pr, checked)
    clean = cohort["clean"]
    known = cohort["known"]
    missing = cohort["missing"]
    mature = cohort["mature"]
    extra: dict[str, Any] = {
        "knownUSD": known,
        "fallbackUSD": cohort["fallback"],
        "knownUSDCleanMerges": cohort["cleanKnown"],
        "knownCleanWorkCostPerCleanMerge": round(cohort["cleanKnown"] / clean, 4) if clean else None,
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
            for r in merge_rows
            if r.get("repo") and type(r.get("pr")) is int and shift_lo <= r["at"] < shift_hi
        }
        if shifted_merges:
            sc = _cost_cohort(hotfixes, costs, weights, shifted_merges, now, by_pr, checked)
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
