"""Built-in Board plugins registered lazily by ``board.plugins``."""
from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ..plugins import BasePlugin, PluginContext, PluginManifest
from .morning_report import MorningReportPlugin
from .storage_manager import StorageBackend, StorageManagerPlugin, resolve_storage_backend

__all__ = ["MorningReportPlugin", "StatsMetricService", "StatsPlugin", "StorageBackend", "StorageManagerPlugin", "resolve_storage_backend"]

if TYPE_CHECKING:
    from .stats_plugin import StatsMetricService


def __getattr__(name: str) -> Any:
    if name == "StatsMetricService":
        from .stats_plugin import StatsMetricService
        return StatsMetricService
    raise AttributeError(name)


PLUGIN_ID = "stats"
TAB_ID = "morning-report"


class StatsPlugin(BasePlugin):
    """Core-shipped stats plugin: a typed metric service and the Morning Report tab, with no work at start or tick."""

    manifest = PluginManifest(
        id=PLUGIN_ID,
        name="Stats",
        version="1.0.0",
        description="Stats metrics and scorecard service with the Morning Report tab; loads only when used",
        default_enabled=True,
        tick_interval_s=3600.0,
        capabilities=("stats_metrics", "scorecard", "morning_report_tab"),
        source="builtin",
        tier="core",
        ui_slots=(f"tab:{TAB_ID}",),
    )

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        return {"ok": True}                                    # nothing to precompute

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        import sys
        loaded = "board.statscache" in sys.modules
        if not loaded:
            return {"ok": True, "loaded": False, "ready": False}
        from .. import statscache
        return {"ok": True, "loaded": True, "ready": statscache.current() is not None,
                "building": bool(statscache.rebuilding())}

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        st = self.status(ctx)
        headline = "not loaded yet" if not st["loaded"] else ("ready" if st["ready"] else "building")
        return {"pluginId": self.manifest.id, "title": self.manifest.name, "status": "ok", "headline": headline,
                "details": ["Loads when the stats or the Morning Report tab are first opened"],
                "metrics": {}, "actions": [], "updatedAt": None}

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        from .stats_plugin import handle_action
        return handle_action(action, params)
