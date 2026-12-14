"""Compatibility import for :mod:`board.surface.relay`."""
import sys as _sys
from .surface import relay as _implementation
from .surface.relay import *  # noqa: F403
from .surface.relay import (
    _key as _key,
    _lock as _lock,
    _seen as _seen,
)

_sys.modules[__name__] = _implementation
