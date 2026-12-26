"""Versioned, content-free measurements. Legacy scalar samples stay in quality.summary."""

import json
import math
import queue
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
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
            previous = latest.get(key)
            latest[key] = {**r, "at": min(previous["at"], r["at"])} if previous and r["metric"] == "green" else r
        elif r["metric"] == "green" and r["at"] < latest[key]["at"]:
            latest[key] = {**latest[key], "at": r["at"]}
    return sorted(latest.values(), key=lambda r: r["at"])


def percentile(values: list[float], p: float) -> float | None:
    return sorted(values)[math.ceil(len(values) * p) - 1] if values else None


def union(spans: Iterable[tuple[float, float]]) -> float:
    end = total = 0.0
    for a, b in sorted(spans):
        total += max(0, b - max(a, end))
        end = max(end, b)
    return total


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

    def valid(r: Row) -> bool:
        return (bool(r.get("callId")) and number(r.get("usd")) and number(r.get("weight")) and r["weight"] > 0
                and math.isclose(weights[r["callId"]], 1) and r.get("basis") == "api" and bool(r.get("priceSource"))
                and "fallback" not in r["priceSource"] and pricing.FALLBACK_SOURCE not in r["priceSource"]
                and (r.get("engine") != engines.CODEX or r["priceSource"] != "usage-ledger"))
    for k, m in mature.items():
        lines = [r for r in costs if (r.get("repo"), r.get("pr")) == k and r["at"] <= m["at"]]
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
        for r in costs:
            if (r.get("repo"), r.get("pr")) != k or r["at"] > m["at"]:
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
