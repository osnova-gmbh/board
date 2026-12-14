"""Compatibility import for :mod:`board.orchestration.cloudmerge`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.cloudmerge import *  # noqa: F403
    from .orchestration.cloudmerge import (
        _gh as _gh,
        _work as _work,
    )

_alias(__name__, "board.orchestration.cloudmerge")
