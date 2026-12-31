"""My Plugin: a standard Board plugin (see docs/plugins.md)."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from board import plugins


class MyPlugin(plugins.BasePlugin):
    """Counts starts, ticks and pings; persists them in ``data.json`` and shows them on a card."""

    def start(self, ctx: plugins.PluginContext) -> None:
        data = ctx.load_data()
        data["starts"] = int(data.get("starts") or 0) + 1
        data["running"] = True
        ctx.save_data(data)

    def stop(self, ctx: plugins.PluginContext) -> None:
        data = ctx.load_data()
        data["running"] = False
        ctx.save_data(data)

    def tick(self, ctx: plugins.PluginContext, now: float) -> dict[str, Any]:
        data = ctx.load_data()
        data["ticks"] = int(data.get("ticks") or 0) + 1
        data["lastTickAt"] = now
        ctx.save_data(data)
        return {"ticks": data["ticks"]}

    def status(self, ctx: plugins.PluginContext) -> dict[str, Any]:
        data = ctx.load_data()
        return {
            "ok": True,
            "running": bool(data.get("running")),
            "starts": int(data.get("starts") or 0),
            "ticks": int(data.get("ticks") or 0),
            "pings": int(data.get("pings") or 0),
            "lastNote": str(data.get("lastNote") or ""),
        }

    def card(self, ctx: plugins.PluginContext) -> dict[str, Any]:
        st = self.status(ctx)
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "ok",
            "headline": f"Pings: {st['pings']}",
            "details": [f"Ticks: {st['ticks']}", f"Starts: {st['starts']}"],
            "metrics": st,
            "actions": [{"action": "ping", "label": "Send ping"}],
        }

    def handle_action(self, ctx: plugins.PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "status":
            return self.status(ctx)
        if action == "ping":
            note = str(params.get("note") or ctx.settings().get("label") or "ok")[:200]
            data = ctx.load_data()
            data["pings"] = int(data.get("pings") or 0) + 1
            data["lastNote"] = note
            ctx.save_data(data)
            emitted = ctx.emit_event("ping", f"{self.manifest.name} ping: {note}", level="soon")
            return {"pong": True, "note": note, "pings": data["pings"], "event": bool(emitted)}
        raise ValueError(f"unknown action: {action}")


def create_plugin() -> MyPlugin:
    return MyPlugin()
