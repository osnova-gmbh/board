"""The core runtime is usable before plugin discovery and while optional plugins are stopped."""
from collections.abc import Mapping
from typing import Any

from ...engines import REGISTRY
from ..host import BasePlugin, PluginContext
from . import manifests


class AgentRuntimePlugin(BasePlugin):
    manifest = manifests.AGENT_RUNTIME
    registry = REGISTRY

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        return {"ok": True, "engines": list(self.registry.names(work=True))}

    def describe(self) -> dict[str, object]:
        return dict(manifests.AGENT_RUNTIME_SPEC)

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "status":
            return self.status(ctx)
        raise ValueError(f"unknown agent runtime action: {action}")
