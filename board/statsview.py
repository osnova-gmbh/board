"""Compatibility import for :mod:`board.surface.statsview`."""
import sys as _sys
from .surface import statsview as _implementation
from .surface.statsview import *  # noqa: F403
from .surface.statsview import (
    _day as _day,
    _fmt as _fmt,
    _hour as _hour,
    _index as _index,
    _r as _r,
    _slice as _slice,
)

_sys.modules[__name__] = _implementation
