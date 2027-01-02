"""Moved to board/core/app.py; this name stays the same module (board/core/__init__.py alias)."""
from typing import TYPE_CHECKING

from .core import alias

if TYPE_CHECKING:
    from .core.app import *  # noqa: F403

alias(__name__, "app")
