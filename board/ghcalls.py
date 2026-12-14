"""Compatibility import for :mod:`board.core.ghcalls`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .core.ghcalls import *  # noqa: F403
    from .core.ghcalls import (
        _calls as _calls,
        _count as _count,
        _etags as _etags,
        _kept as _kept,
        _limited as _limited,
        _lock as _lock,
        _note_rate as _note_rate,
        _rate as _rate,
        _rate_asked as _rate_asked,
        _run as _run,
        _since as _since,
        _split as _split,
        _totals as _totals,
    )

_alias(__name__, "board.core.ghcalls")
