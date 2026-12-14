"""Compatibility import for :mod:`board.orchestration.reviews`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.reviews import *  # noqa: F403
    from .orchestration.reviews import (
        _digest as _digest,
    )

_alias(__name__, "board.orchestration.reviews")
