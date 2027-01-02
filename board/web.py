"""Moved to board/core/web.py; this name stays the same module (board/core/__init__.py alias)."""
from typing import TYPE_CHECKING

from .core import alias

if TYPE_CHECKING:
    from .core.web import *  # noqa: F403

alias(__name__, "web")
