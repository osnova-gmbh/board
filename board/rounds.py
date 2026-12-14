"""Compatibility import for :mod:`board.orchestration.rounds`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.rounds import *  # noqa: F403
    from .orchestration.rounds import (
        _going as _going,
        _last_change as _last_change,
        _round_once as _round_once,
        _running as _running,
    )

_alias(__name__, "board.orchestration.rounds")
