"""Built-in Board plugins registered lazily by ``board.plugins``."""
from __future__ import annotations

from .morning_report import MorningReportPlugin
from .storage_manager import StorageBackend, StorageManagerPlugin, resolve_storage_backend
from .system_health import SystemHealthPlugin

__all__ = ["MorningReportPlugin", "StorageBackend", "StorageManagerPlugin", "SystemHealthPlugin", "resolve_storage_backend"]
