"""Compatibility import for :mod:`board.orchestration.limits`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.limits import *  # noqa: F403
    from .orchestration.limits import (
        _stamp as _stamp,    )

_alias(__name__, "board.orchestration.limits")
