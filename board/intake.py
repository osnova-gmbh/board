"""Compatibility import for :mod:`board.orchestration.intake`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.intake import *  # noqa: F403
    from .orchestration.intake import (
        _proc as _proc,
        _timer as _timer,
    )

_alias(__name__, "board.orchestration.intake")
