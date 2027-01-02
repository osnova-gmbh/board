"""Built-in Board plugins, imported lazily.

``import board.plugins.builtin`` costs nothing: each plugin class (and its heavy dependencies) is imported on first
attribute access. The registry itself never touches these names: it registers :data:`manifests.BUILTIN_SPECS` as lazy
stand-ins and imports a plugin's module only when the plugin is first used.
"""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .agent_runtime_plugin import AgentRuntimePlugin
    from .experiments import ExperimentsPlugin
    from .morning_report import MorningReportPlugin
    from .stats import StatsPlugin
    from .stats_plugin import StatsMetricService
    from .storage_manager import StorageBackend, StorageManagerPlugin, resolve_storage_backend

_LAZY = {
    "AgentRuntimePlugin": "agent_runtime_plugin",
    "StatsPlugin": "stats",
    "ExperimentsPlugin": "experiments",
    "StatsMetricService": "stats_plugin",
    "FleetPlugin": "fleet",
    "HistoryPlugin": "history",
    "MorningReportPlugin": "morning_report",
    "OrchestrationPlugin": "orchestration",
    "StorageBackend": "storage_manager",
    "StorageManagerPlugin": "storage_manager",
    "resolve_storage_backend": "storage_manager",
}

__all__ = ["AgentRuntimePlugin", "ExperimentsPlugin", "MorningReportPlugin", "StatsMetricService", "StatsPlugin", "StorageBackend", "StorageManagerPlugin", "resolve_storage_backend"]


def __getattr__(name: str) -> Any:
    mod = _LAZY.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{mod}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
