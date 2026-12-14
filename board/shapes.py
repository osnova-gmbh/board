"""Compatibility import for :mod:`board.core.shapes`."""
import sys as _sys
from .core import shapes as _implementation
from .core.shapes import *  # noqa: F403

_sys.modules[__name__] = _implementation
