"""Compatibility import for :mod:`board.orchestration.bulk`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.bulk import *  # noqa: F403
    from .orchestration.bulk import (
        _IDENTITY as _IDENTITY,
        _check as _check,
        _identity as _identity,
        _live as _live,
        _quiet as _quiet,
        _steps as _steps,    )

_alias(__name__, "board.orchestration.bulk")
