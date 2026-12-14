"""Compatibility import for :mod:`board.orchestration.status`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.status import *  # noqa: F403
    from .orchestration.status import (
        _closes_only as _closes_only,
    )

_alias(__name__, "board.orchestration.status")
