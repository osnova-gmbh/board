"""Compatibility import for :mod:`board.core.cleanup`."""
import sys as _sys
from .core import cleanup as _implementation
from .core.cleanup import *  # noqa: F403

from .core.cleanup import (
    _WIN as _WIN,
    _alive as _alive,
    _children as _children,
    _cmdlines as _cmdlines,
    _gone_within as _gone_within,
    _inside as _inside,
    _is_link as _is_link,
    _lock as _lock,
    _markers as _markers,
    _real as _real,
    _remove as _remove,
    _scan as _scan,
    _script_of as _script_of,
    _stop as _stop,
    _why as _why,
    _writable_again as _writable_again,
)

_sys.modules[__name__] = _implementation
