"""Compatibility import for :mod:`board.orchestration.waits`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.waits import *  # noqa: F403
    from .orchestration.waits import (
        _fact as _fact,    )

_alias(__name__, "board.orchestration.waits")
