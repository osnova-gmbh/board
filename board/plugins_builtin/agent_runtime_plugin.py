"""The core runtime is usable before plugin discovery and while optional plugins are stopped."""
from typing import Any

from ..engines import REGISTRY
from ..plugins import BasePlugin, PluginContext, PluginManifest


class AgentRuntimePlugin(BasePlugin):
    manifest = PluginManifest(
        id="agent_runtime", name="Agent runtime", version="1.0.0",
        description="Local agent drivers and their runtime capabilities",
        default_enabled=True, capabilities=("agent_runtime",), tier="core", source="builtin",
    )
    registry = REGISTRY

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        return {"ok": True, "engines": list(self.registry.names(work=True))}
