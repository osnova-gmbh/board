"""Compatibility import for :mod:`board.orchestration.cloud`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.cloud import *  # noqa: F403
    from .orchestration.cloud import (
        _git as _git,
        _inside as _inside,
    )

_alias(__name__, "board.orchestration.cloud")
