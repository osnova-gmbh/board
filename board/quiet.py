"""Compatibility import for :mod:`board.orchestration.quiet`."""
import sys as _sys
from .orchestration import quiet as _implementation
from .orchestration.quiet import *  # noqa: F403
from .orchestration.quiet import (
    _from_state as _from_state,
    _ids as _ids,
    _lock as _lock,
    _marked as _marked,
    _names as _names,
    _under_way as _under_way,
)

_sys.modules[__name__] = _implementation
