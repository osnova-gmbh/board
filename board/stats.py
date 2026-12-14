"""Compatibility import for :mod:`board.core.stats`."""
import sys as _sys
from .core import stats as _implementation
from .core.stats import *  # noqa: F403

from .core.stats import (
    _archive_memo as _archive_memo,
    _decision_log as _decision_log,
    _match as _match,
    _memo as _memo,
    _memo_lock as _memo_lock,
    _memoized as _memoized,
    _messages as _messages,
    _near as _near,
)

_sys.modules[__name__] = _implementation
