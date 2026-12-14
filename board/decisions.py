"""Compatibility import for :mod:`board.orchestration.decisions`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.decisions import *  # noqa: F403
    from .orchestration.decisions import (
        _again as _again,
        _decide_next as _decide_next,
        _engine_busy as _engine_busy,
        _spawn_lock as _spawn_lock,
    )

_alias(__name__, "board.orchestration.decisions")
