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

from . import generations, quality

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


def emit(metric: str, **fields: Any) -> None:
    global _worker, lost
    row = event(metric, uuid.uuid4().hex, time.time(), "board", **fields)
    with _lock:
        if _worker is None:
            _worker = threading.Thread(target=_write, daemon=True, name="quality-writer")
            _worker.start()
    try:
        _pending.put_nowait((quality.LEDGER, row))
    except queue.Full:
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
    clean = len(covered) - len(hit)
    costs = [r for r in rows if r["metric"] == "allocation"]
    weights: Counter[str] = Counter()
    for r in costs:
        if r.get("callId") and number(r.get("weight")):
            weights[r["callId"]] += r["weight"]
    known = 0.0
    missing = len(mature) - len(covered)
    for k, m in mature.items():
        lines = [r for r in costs if (r.get("repo"), r.get("pr")) == k and r["at"] <= m["at"]]
        if not lines or not m.get("allocationComplete"):
            missing += 1
        seen = set()
        for r in lines:
            call = r.get("callId")
            if (
                not call
                or call in seen
                or not number(r.get("usd"))
                or not number(r.get("weight"))
                or weights[call] > 1
                or r.get("basis") != "api"
                or not r.get("priceSource")
            ):
                missing += 1
                continue
            seen.add(call)
            known += r["usd"] * r["weight"]
    result["costPerCleanMergedPR"] = metric(
        lo,
        hi,
        "USD",
        "API equivalent",
        len(mature),
        known / clean if clean and not missing else None,
        known,
        clean,
        missing,
        knownUSD=known,
        pending=len(merges) - len(mature),
        unassignedWeight=sum(max(0, 1 - v) for v in weights.values()),
    )
    return result
