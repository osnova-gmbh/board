"""Compatibility import for :mod:`board.authority.drivers`."""
import sys as _sys
from .authority import drivers as _implementation
from .authority.drivers import *  # noqa: F403
from .authority.drivers import (
    _lock as _lock,
    _read as _read,
    _seen as _seen,
    _under as _under,
    _write as _write,
)

_sys.modules[__name__] = _implementation
