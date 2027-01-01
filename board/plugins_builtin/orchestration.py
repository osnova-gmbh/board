"""Orchestration: the core-shipped plugin boundary around the board's orchestration modules.

One named boundary for what happens to threads over time: ``board/orch.py`` (ORCH's events loop and watches),
``board/multi_orch.py`` (the base and scoped orchestrators), ``board/rounds.py`` (ORCH's review rounds) and
``board/decisions.py`` (the decision after each run). The AI Supervisor (``board/supervisor.py``) sits above it.

The plugin is a read-only view: it drives nothing. ORCH's events loop keeps running the watches, and every
``/api/*`` endpoint those modules serve stays where it is. Its card and ``status``/``orchestrators``/``rounds``
actions read the same state those endpoints read, so the Plugins panel shows orchestration as one unit."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from ..plugins import BasePlugin, PluginContext, PluginManifest

MODULES = ("orch", "multi_orch", "rounds", "decisions")


def _orchestrators() -> list[dict[str, Any]]:
    from .. import multi_orch
    return multi_orch.list_orchestrators(include_retired=False)


def _rounds() -> dict[str, Any]:
    from .. import rounds, store
    with store.lock:
        return rounds.page_view()


def _deciding() -> int:
    from .. import store
    with store.lock:
        threads = store.state.get("threads") or {}
        return sum(1 for t in threads.values() if isinstance(t, dict) and t.get("deciding"))


def _watches() -> dict[str, int]:
    from .. import orch
    health = orch.watch_health()
    return {"total": len(orch.WATCHES), "failing": sum(1 for h in health.values() if h["consecutiveFailures"])}


class OrchestrationPlugin(BasePlugin):
    """Core boundary over orch, multi_orch, rounds and decisions (read-only; ORCH's events loop does the work)."""

    manifest = PluginManifest(
        id="orchestration",
        name="Orchestration",
        version="1.0.0",
        description="ORCH, scoped orchestrators, review rounds and run decisions as one core boundary",
        default_enabled=True,
        tick_interval_s=3600.0,
        capabilities=("orchestration", *MODULES),
        source="builtin",
        tier="core",
    )

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        return {"ok": True}          # nothing to drive: orch.events_loop runs the watches

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        orchs = _orchestrators()
        by_status = Counter(str(o.get("status") or "") for o in orchs)
        return {"ok": True, "modules": list(MODULES), "orchestrators": len(orchs),
                "orchestratorsByStatus": dict(by_status), "rounds": _rounds(), "deciding": _deciding(),
                "watches": _watches()}

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        st = self.status(ctx)
        rnd = st["rounds"]
        watches = st["watches"]
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "warn" if watches["failing"] else "ok",
            "headline": f"{st['orchestrators']} orchestrators · {st['deciding']} deciding",
            "details": [f"Review rounds {'every ' + str(rnd['every_min']) + ' min' if rnd['on'] else 'off'}",
                        f"Watches: {watches['total']} ({watches['failing']} failing)"],
            "metrics": {"orchestrators": st["orchestrators"], "deciding": st["deciding"],
                        "watchesFailing": watches["failing"]},
            "actions": [],
            "updatedAt": None,
        }

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "status":
            return self.status(ctx)
        if action == "orchestrators":
            return {"ok": True, "orchestrators": _orchestrators()}
        if action == "rounds":
            return {"ok": True, "rounds": _rounds()}
        return super().handle_action(ctx, action, params)
