"""Compatibility import for :mod:`board.core.statscache`."""
import sys as _sys
from .core import statscache as _implementation
from .core.statscache import *  # noqa: F403

from .core.statscache import (
    _build_lock as _build_lock,
    _facts as _facts,
    _input_sig as _input_sig,
    _inputs as _inputs,
    _lock as _lock,
    _loop as _loop,
    _messages_sig as _messages_sig,
    _progress as _progress,
    _set_progress as _set_progress,
    _stat_sig as _stat_sig,
    _thread as _thread,
    _viewed as _viewed,
    _wake as _wake,
)

_sys.modules[__name__] = _implementation
