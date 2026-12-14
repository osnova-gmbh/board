"""Compatibility import for :mod:`board.orchestration.reader`."""
import sys as _sys
from .orchestration import reader as _implementation
from .orchestration.reader import *  # noqa: F403
from .orchestration.reader import (
    _HttpProvider as _HttpProvider,
    _cost as _cost,
    _failed as _failed,
    _fails as _fails,
    _label as _label,
    _lock as _lock,
    _log_lock as _log_lock,
    _note_down as _note_down,
    _now as _now,
    _number as _number,
    _open_until as _open_until,
    _pending as _pending,
    _shadow_run as _shadow_run,
    _threads as _threads,
)

_sys.modules[__name__] = _implementation

if __name__ == "__main__":
    import json as _json
    print(_json.dumps(_implementation.gate(), indent=1))
