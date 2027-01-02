"""Stats built-in plugin: a strictly lazy, core-shipped wrapper over the stats modules.

Importing this module, registering the plugin, starting it and ticking it never import or build anything from
``board/stats.py``, ``board/statscache.py``, ``board/scorecard.py`` or ``board/usage.py``: those load inside the
action that needs them. Nothing is precomputed at board start; the first look at the stats (the page, or an action
here) starts the background builder. The typed metric service (``StatsMetricService``) only reads the last build and
never waits on one, so a caller is never blocked. The metrics feedback loop is deliberately not wired here."""
from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any, TypedDict

from .stats import StatsPlugin as StatsPlugin

TAB_ID = "morning-report"

PERIODS = ("day", "week", "month")


class MetricsSnapshot(TypedDict):
    """One read of the metric service: ``ready`` is False until the first background build is done."""
    ready: bool
    period: str
    stale: bool
    builtAt: float | None
    metrics: dict[str, Any]
    scorecard: dict[str, Any]
    progress: dict[str, Any]


class StatsMetricService:
    """Typed, non-blocking read access to the stats facts. Safe to call from any thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def snapshot(self, period: str = "week", filters: Mapping[str, list[str]] | None = None, *,
                 start_builder: bool = True) -> MetricsSnapshot:
        if period not in PERIODS:
            raise ValueError(f"period must be one of {', '.join(PERIODS)}")
        flt = {k: list(v) for k, v in (filters or {}).items()}
        from ... import scorecard, stats, statscache            # loaded on the first read, never at import
        if start_builder:
            statscache.viewed()                                 # starts the builder if it isn't running; returns at once
        facts = statscache.current()
        progress = dict(statscache.progress())
        if facts is None:
            return {"ready": False, "period": period, "stale": True, "builtAt": None, "metrics": {},
                    "scorecard": {}, "progress": progress}
        metrics = stats.report(period, flt, facts["stats"], facts["at"], facts["legacy"])
        card = scorecard.report(facts, 1 if period == "day" else 7, flt, "")
        return {"ready": True, "period": period, "stale": bool(statscache.stale()), "builtAt": float(facts["at"]),
                "metrics": metrics, "scorecard": card, "progress": progress}


SERVICE = StatsMetricService()


def handle_action(action: str, params: Mapping[str, Any]) -> dict[str, Any]:
    if action == "metrics":
        snap = SERVICE.snapshot(_period(params.get("period")), _filters(params.get("filters")))
        return dict(snap)
    if action == "morning_report_tab":
        from ... import morning_report
        tag = str(params.get("tag") or "")
        snap = SERVICE.snapshot(_period(params.get("period")), None)
        raw = morning_report.load_data().get("latest")   # the stored report only: this never makes one (no GitHub calls)
        report = morning_report.view(raw, tag=tag) if isinstance(raw, dict) else None
        return {"tab": TAB_ID, "report": report,
                "metrics": {"ready": snap["ready"], "stale": snap["stale"], "metrics": snap["metrics"]}}
    raise ValueError(f"unknown stats action: {action}")


def _period(raw: Any) -> str:
    return "week" if raw is None else str(raw)


def _filters(raw: Any) -> dict[str, list[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or not all(isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) for x in v)
                                               for k, v in raw.items()):
        raise ValueError("filters must map a dimension to a list of strings")
    return {k: list(v) for k, v in raw.items()}
