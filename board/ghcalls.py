"""Compatibility import for :mod:`board.core.ghcalls`."""
import sys as _sys
from .core import ghcalls as _implementation
from .core.ghcalls import *  # noqa: F403

_sys.modules[__name__] = _implementation
