"""Compatibility import for :mod:`board.surface.payload`."""
import sys as _sys
from .surface import payload as _implementation
from .surface.payload import *  # noqa: F403
from .surface.payload import (
    _dumps as _dumps,
    _msg as _msg,
)

_sys.modules[__name__] = _implementation
