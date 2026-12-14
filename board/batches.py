"""Compatibility import for :mod:`board.orchestration.batches`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.batches import *  # noqa: F403
    from .orchestration.batches import (
        _WORD as _WORD,
        _box as _box,
        _branches as _branches,
        _state_of as _state_of,    )

_alias(__name__, "board.orchestration.batches")
