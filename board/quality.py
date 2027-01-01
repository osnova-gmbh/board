"""Append independent measurements. Rates are fractions, times in the units named.
Record one observation per sample (including one cost per clean merge). Missing
observations never count as zero. CI red minutes are additive intervals.
"""
import json
import math
import threading
import time
from typing import Any

from .core import config

LEDGER = config.DATA / "quality.jsonl"
BETTER = {"mutationKillRate": 1, "realTestRatio": 1, "ciRedMinutes": -1, "revertHotfixRate24h": -1,
          "coldLoadMs": -1, "ssePayloadKB": -1, "warmStatsMs": -1, "canaryPassRate": 1, "costPerCleanMergedPR": -1}
_lock = threading.Lock()


def _valid(key: str, value: Any) -> bool:
    if key == "canary":
        return isinstance(value, bool)
    return (key in BETTER and key != "canaryPassRate" and type(value) in (float, int)
            and 0 <= value < math.inf and (key not in {"mutationKillRate", "realTestRatio", "revertHotfixRate24h"} or value <= 1))


def record(*, at: float | None = None, **facts: float | bool) -> None:
    stamp = time.time() if at is None else at
    if not math.isfinite(stamp) or not facts or not all(_valid(k, v) for k, v in facts.items()):
        raise ValueError("invalid quality measurement")
    with _lock, LEDGER.open("a", encoding="utf-8") as out:
        out.write(json.dumps({"at": stamp, **facts}) + "\n")


def summary(days: float = 7, *, lo: float | None = None, hi: float | None = None) -> dict[str, Any]:
    """Mean of each sampled metric in [lo, hi), with totals for red time and canary outcomes."""
    end = time.time() if hi is None else hi
    upto = (lambda at: at <= end) if hi is None else (lambda at: at < end)      # "until now" takes a row written this very tick (a coarse clock, Windows, gives it the same time)
    start = end - days * 86400 if lo is None else lo
    sums: dict[str, float] = {}
    counts: dict[str, int] = {}
    try:
        with LEDGER.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if '"schema": 2,' in line:       # a schema-2 measurement (measurements.py): never a legacy sample
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("schema") == 2 or type(row.get("at")) not in (int, float) or not (start <= row["at"] and upto(row["at"])):
                    continue
                for key, value in row.items():
                    if _valid(key, value):
                        metric = "canaryPassRate" if key == "canary" else key
                        sums[metric] = sums.get(metric, 0) + value
                        counts[metric] = counts.get(metric, 0) + 1
    except OSError:
        return {}
    result = {k: round(v if k == "ciRedMinutes" else v / counts[k], 6) for k, v in sums.items()}
    if "canaryPassRate" in counts:
        passes = int(sums["canaryPassRate"])
        result.update(canaryPassed=passes, canaryFailed=counts["canaryPassRate"] - passes)
    return result


def health() -> str:
    data = summary()
    labels = {"canaryFailed": "canary failures", "ciRedMinutes": "red min", "revertHotfixRate24h": "24h revert/hotfix",
              "mutationKillRate": "mutation kill", "realTestRatio": "real tests", "costPerCleanMergedPR": "cost/clean PR",
              "coldLoadMs": "cold ms", "ssePayloadKB": "SSE KB", "warmStatsMs": "stats ms"}
    parts = [f"{label} {data[k]:g}" for k, label in labels.items() if k in data]
    return "Quality (7d) · " + ", ".join(parts[:4]) if parts else ""
