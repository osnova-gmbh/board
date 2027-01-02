"""Moved to board/core/payload.py; this name stays the same module (board/core/__init__.py alias)."""
from typing import TYPE_CHECKING

from .core import alias

if TYPE_CHECKING:
    from .core.payload import *  # noqa: F403

alias(__name__, "payload")
