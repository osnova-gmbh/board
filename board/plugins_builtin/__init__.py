"""Built-in Board plugins registered lazily by ``board.plugins``."""
from __future__ import annotations

from .agent_runtime_plugin import AgentRuntimePlugin
from .morning_report import MorningReportPlugin
from .storage_manager import StorageBackend, StorageManagerPlugin, resolve_storage_backend

__all__ = ["AgentRuntimePlugin", "MorningReportPlugin", "StorageBackend", "StorageManagerPlugin", "resolve_storage_backend"]
