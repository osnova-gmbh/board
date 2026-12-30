"""Built-in Board plugins registered lazily by ``board.plugins``."""
from __future__ import annotations

from .storage_manager import StorageBackend, StorageManagerPlugin, resolve_storage_backend

__all__ = ["StorageBackend", "StorageManagerPlugin", "resolve_storage_backend"]
