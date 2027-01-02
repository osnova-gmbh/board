"""Lifecycle of the core orchestration service."""
import os
from collections.abc import Callable, Mapping
from typing import Any

from ... import event_bus
from ...builtin.manifests import BUILTIN_DESCRIBE, ORCHESTRATION
from ...host import BasePlugin, PluginContext

WATCH: event_bus.Topic[float] = event_bus.Topic("orchestration.watch", float)


def _dispatch(event: event_bus.Event[float]) -> None:
    """Resolve watches only on the first heartbeat and dispatch them on single-flight workers."""
    from . import decisions, orch, resolution

    watches: list[Callable[[], object]] = [
        decisions.policy_changed, decisions.stale_deciding, decisions.undecided_answers,
        decisions.auto_accept_due, resolution.sweep,
    ]
    if os.environ.get("BOARD_FLEET_MODE", "").strip().lower() not in ("1", "true", "yes", "on"):
        from . import rounds, supervisor
        watches.extend((rounds.tick, supervisor.retire_watch, supervisor.periodic_tick))
    orch.dispatch_watches(watches)


class OrchestrationPlugin(BasePlugin):
    manifest = ORCHESTRATION

    def __init__(self) -> None:
        self._subscription: event_bus.Subscription | None = None

    def describe(self) -> dict[str, object]:
        return BUILTIN_DESCRIBE[self.manifest.id]

    def start(self, ctx: PluginContext) -> None:
        if self._subscription is None:
            self._subscription = event_bus.get_bus().subscribe(WATCH, _dispatch, max_queue=1, name=self.manifest.id)

    def stop(self, ctx: PluginContext) -> None:
        if self._subscription is not None:
            self._subscription.cancel()
            self._subscription = None

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action != "status":
            return super().handle_action(ctx, action, params)
        from . import orch
        return {"ok": True, "watches": orch.watch_health()}
