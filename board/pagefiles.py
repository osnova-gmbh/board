"""Compatibility import for :mod:`board.surface.pagefiles`."""
import sys as _sys
from .surface import pagefiles as _implementation
from .surface.pagefiles import *  # noqa: F403
from .surface.pagefiles import (
    _NO_WINDOW as _NO_WINDOW,
    _cache as _cache,
    _git as _git,
    _head as _head,
    _lock as _lock,
)

_sys.modules[__name__] = _implementation
