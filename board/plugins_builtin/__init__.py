"""Built-in Board plugins registered lazily by ``board.plugins``."""
from __future__ import annotations

from typing import Any

from .morning_report import MorningReportPlugin
from .storage_manager import StorageBackend, StorageManagerPlugin, resolve_storage_backend

__all__ = ["HistoryPlugin", "MorningReportPlugin", "StorageBackend", "StorageManagerPlugin", "resolve_storage_backend"]


def __getattr__(name: str) -> Any:
    """``HistoryPlugin`` is strictly lazy: its module is not imported until the name is first asked for."""
    if name == "HistoryPlugin":
        from .history_plugin import HistoryPlugin
        return HistoryPlugin
    raise AttributeError(name)
