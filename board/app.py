"""Compatibility import for :mod:`board.surface.app`."""
import sys as _sys
from .surface import app as _implementation
from .surface.app import *  # noqa: F403

_sys.modules[__name__] = _implementation
