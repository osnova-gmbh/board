"""Compatibility import for :mod:`board.orchestration.runsettings`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.runsettings import *  # noqa: F403
    from .orchestration.runsettings import (
        _get as _get,
        _read as _read,
        _s as _s,
        _save_lock as _save_lock,
        _state_value as _state_value,
        _write as _write,    )

_alias(__name__, "board.orchestration.runsettings")
