"""Compatibility import for :mod:`board.core.tokenstats`."""
import sys as _sys
from .core import tokenstats as _implementation
from .core.tokenstats import *  # noqa: F403

from .core.tokenstats import (
    _add as _add,
    _cache as _cache,
    _empty as _empty,
    _finish as _finish,
    _ledger as _ledger,
)

_sys.modules[__name__] = _implementation
