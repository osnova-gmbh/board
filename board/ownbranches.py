"""Compatibility import for :mod:`board.authority.ownbranches`."""
import sys as _sys
from .authority import ownbranches as _implementation
from .authority.ownbranches import *  # noqa: F403
from .authority.ownbranches import (
    _file as _file,
    _folder as _folder,
    _from_logs as _from_logs,
    _lock as _lock,
    _read as _read,
    _write as _write,
)

_sys.modules[__name__] = _implementation
