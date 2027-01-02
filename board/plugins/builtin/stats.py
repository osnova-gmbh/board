"""Lightweight stats lifecycle. Load the metric service only on demand."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..host import BasePlugin, PluginContext
from . import manifests


class StatsPlugin(BasePlugin):
    """Core-shipped stats plugin: a typed metric service and the Morning Report tab, with no work at start or tick."""

    manifest = manifests.STATS

    def describe(self) -> dict[str, Any]:
        return dict(manifests.STATS_SPEC)

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        return {"ok": True}                                    # nothing to precompute

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        import sys
        loaded = "board.statscache" in sys.modules
        if not loaded:
            return {"ok": True, "loaded": False, "ready": False}
        from ... import statscache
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
