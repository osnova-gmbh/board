"""Compatibility import for :mod:`board.orchestration.looking`."""
import sys as _sys
from .orchestration import looking as _implementation
from .orchestration.looking import *  # noqa: F403

_sys.modules[__name__] = _implementation
