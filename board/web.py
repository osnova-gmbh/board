"""Compatibility import for :mod:`board.surface.web`."""
import sys as _sys
from .surface import web as _implementation
from .surface.web import *  # noqa: F403
from .surface.web import (
    _after_send as _after_send,
    _start_locks as _start_locks,
    _start_locks_guard as _start_locks_guard,
)

_sys.modules[__name__] = _implementation
