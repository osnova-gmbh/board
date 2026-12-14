"""Compatibility import for :mod:`board.orchestration.orders`."""
import sys as _sys
from .orchestration import orders as _implementation
from .orchestration.orders import *  # noqa: F403

_sys.modules[__name__] = _implementation
