"""The Fleet built-in plugin class (the lazy runtime helpers it drives are in ``fleet_plugin.py``).

Kept apart from ``fleet_plugin.py`` because it imports the plugin host: the board imports the light helpers at its
start (settings, federation), and the host and this class only when the plugin is first used."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import manifests
from .fleet_plugin import PLUGIN_ID, RUNTIME, fleet_view, restart_federation, runtime_status, start_runtime, stop_runtime
from ..host import BasePlugin, PluginContext


class FleetPlugin(BasePlugin):
    """Federation and VPS fleet provisioning, loaded only when used."""

    manifest = manifests.FLEET

    def start(self, ctx: PluginContext) -> None:
        if RUNTIME.armed:                       # the board's own start ran boot(); the host never starts it first
            RUNTIME.submit(start_runtime)

    def stop(self, ctx: PluginContext) -> None:
        RUNTIME.submit(stop_runtime)

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        return {"ok": True, **runtime_status()}

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        st = runtime_status()
        fed, auto = st["federation"], st["autoscale"]
        headline = (f"federation {fed['role']}" if fed["running"] else "federation off") + \
            (" · autoscale on" if auto["running"] else "")
        return {
            "pluginId": PLUGIN_ID,
            "title": self.manifest.name,
            "status": "ok",
            "headline": headline,
            "details": [f"Federation: {'running as ' + fed['role'] if fed['running'] else 'not running'}",
                        f"Autoscale: {'running' if auto['running'] else 'off'}"],
            "metrics": {"federationRunning": int(fed["running"]), "autoscaleRunning": int(auto["running"])},
            "actions": [{"action": "restart_federation", "label": "Restart federation"}] if RUNTIME.armed and st["enabled"] else [],
            "updatedAt": None,
        }

    def describe(self) -> dict[str, Any]:
        """The operations this plugin answers (read by the dynamic CLI, board/plugins/cli.py)."""
        return dict(manifests.FLEET_SPEC)

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "status":
            return runtime_status()
        if action == "restart_federation":
            if not RUNTIME.armed:
                raise RuntimeError("fleet is not armed on this board")
            RUNTIME.submit(restart_federation)
            return {**runtime_status(), "queued": "restart_federation"}
        if action == "nodes":
            return fleet_view()
        raise ValueError(f"unknown fleet action: {action}")
