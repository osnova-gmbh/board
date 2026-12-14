"""Compatibility import for :mod:`board.orchestration.discard`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.discard import *  # noqa: F403
    from .orchestration.discard import (
        _flat as _flat,    )

_alias(__name__, "board.orchestration.discard")
