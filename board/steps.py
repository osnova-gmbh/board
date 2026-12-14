"""Compatibility import for :mod:`board.orchestration.steps`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.steps import *  # noqa: F403
    from .orchestration.steps import (
        _count as _count,
        _decide as _decide,
        _done as _done,
        _fallback as _fallback,
        _flat as _flat,
        _to_user as _to_user,
        _words_yes as _words_yes,
    )

_alias(__name__, "board.orchestration.steps")
