"""Compatibility shim: the built-in plugins moved to :mod:`board.plugins.builtin`.

Names resolve lazily to the objects of the new package, and ``board.plugins_builtin.<module>`` is the very same module
object as ``board.plugins.builtin.<module>`` (aliased in ``sys.modules`` by the submodule shims), so isinstance checks
and patches made through either name agree.
"""
from __future__ import annotations

import importlib
from typing import Any

__all__ = ["AgentRuntimePlugin", "MorningReportPlugin", "StatsMetricService", "StatsPlugin", "StorageBackend", "StorageManagerPlugin", "resolve_storage_backend"]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module("board.plugins.builtin"), name)
