"""Compatibility import for :mod:`board.orchestration.effective`."""
import sys as _sys
from .orchestration import effective as _implementation
from .orchestration.effective import *  # noqa: F403
from .orchestration.effective import (
    _at as _at,
    _clock as _clock,
    _conds_at as _conds_at,
)

_sys.modules[__name__] = _implementation
