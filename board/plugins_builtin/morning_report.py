"""Morning PR Report built-in plugin: a thin wrapper over ``board/morning_report.py``.

The plugin ticks every five minutes and makes the report once per local day at ``plugins.morning-pr-report.hour``
(or ``morning_report_hour``, default 08:00); its card shows the latest counts, and ``handle_action`` exposes
``generate``, ``latest`` and ``action`` (merge, retry, close, snooze on one report item)."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import morning_report
from ..plugins import BasePlugin, PluginContext, PluginManifest


class MorningReportPlugin(BasePlugin):
    """Daily morning PR management report with project-tag grouping and quick decision actions."""

    manifest = PluginManifest(
        id="morning-pr-report",
        name="Morning PR Report",
        version="1.0.0",
        description="Daily morning PR management report with project-tag grouping and quick decision actions",
        default_enabled=True,
        tick_interval_s=300.0,
        capabilities=("morning_report", "pr_management"),
        source="builtin",
    )

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        return morning_report.maybe_generate_scheduled(now)

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        data = morning_report.load_data()
        raw = data.get("latest")
        rep: dict[str, Any] = raw if isinstance(raw, dict) else {}
        return {"ok": True, "hour": morning_report.report_hour(), "lastReportDate": data.get("last_report_date") or "",
                "generatedAt": rep.get("generatedAt") or "", "counts": rep.get("counts") or {}}

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        st = self.status(ctx)
        c = st.get("counts") or {}
        headline = (f"{c.get('merged', 0)} merged · {c.get('retried_merged', 0)} retried · {c.get('not_merged', 0)} open · "
                    f"{c.get('stale', 0)} stale" if st.get("generatedAt") else f"first report at {st['hour']:02d}:00")
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "ok",
            "headline": headline,
            "details": [f"Daily at {st['hour']:02d}:00 local time",
                        f"Decision points: {c.get('decision_points', 0)}",
                        f"Last report: {st.get('generatedAt') or 'none yet'}"],
            "metrics": {k: c.get(k, 0) for k in (*morning_report.CATEGORIES, "decision_points")},
            "actions": [{"action": "generate", "label": "Make report now"}],
            "updatedAt": st.get("generatedAt") or None,
        }

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "generate":
            repos = params.get("repos")
            if repos is not None and (not isinstance(repos, list) or not all(isinstance(r, str) for r in repos)):
                raise ValueError("repos must be a list of owner/name strings")
            include = params.get("include_github")
            if include is not None and not isinstance(include, bool):
                raise ValueError("include_github must be a boolean")
            rep = morning_report.generate(repos=repos, window_hours=_hours(params.get("window_hours")), include_github=include)
            return morning_report.view(rep, tag=str(params.get("tag") or ""))
        if action == "latest":
            return morning_report.latest(tag=str(params.get("tag") or ""), refresh=bool(params.get("refresh")))
        if action == "action":
            item_id, act = params.get("item_id"), params.get("action")
            if not isinstance(item_id, str) or not item_id or not isinstance(act, str) or not act:
                raise ValueError("item_id and action are required")
            try:
                return morning_report.execute_action(item_id, act, actor="user", params=params)
            except KeyError as exc:
                raise ValueError(f"unknown report item: {item_id}") from exc
        raise ValueError(f"unknown morning-pr-report action: {action}")


def _hours(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 1 <= float(raw) <= 24 * 31:
        raise ValueError("window_hours must be a number of hours between 1 and 744")
    return float(raw)
