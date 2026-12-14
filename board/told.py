"""Compatibility import for :mod:`board.orchestration.told`."""
import sys as _sys
from .orchestration import told as _implementation
from .orchestration.told import *  # noqa: F403

_sys.modules[__name__] = _implementation
