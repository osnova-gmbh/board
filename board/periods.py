"""Compatibility import for :mod:`board.core.periods`."""
import sys as _sys
from .core import periods as _implementation
from .core.periods import *  # noqa: F403

from .core.periods import (
    _at as _at,
    _decisions as _decisions,
    _dir as _dir,
    _group as _group,
    _iso as _iso,
    _must as _must,
    _r as _r,
)

_sys.modules[__name__] = _implementation
