"""Built-in Board plugins registered lazily by ``board.plugins``."""
from __future__ import annotations

from .morning_report import MorningReportPlugin
from .stats_plugin import StatsMetricService, StatsPlugin
from .storage_manager import StorageBackend, StorageManagerPlugin, resolve_storage_backend

__all__ = ["MorningReportPlugin", "StatsMetricService", "StatsPlugin", "StorageBackend", "StorageManagerPlugin", "resolve_storage_backend"]
