"""Compatibility import for :mod:`board.core.textrules`."""
import sys as _sys
from .core import textrules as _implementation
from .core.textrules import *  # noqa: F403

_sys.modules[__name__] = _implementation
