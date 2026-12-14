"""Compatibility import for :mod:`board.orchestration.selfupdate`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.selfupdate import *  # noqa: F403
    from .orchestration.selfupdate import (
        _git as _git,
        _last_active as _last_active,
        _lock as _lock,
        _rev as _rev,
        _s as _s,
        _set as _set,
        _sigs as _sigs,    )

_alias(__name__, "board.orchestration.selfupdate")
