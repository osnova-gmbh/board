"""Compatibility import for :mod:`board.surface.remote`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .surface.remote import *  # noqa: F403

_alias(__name__, "board.surface.remote")
