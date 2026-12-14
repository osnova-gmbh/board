"""Compatibility import for :mod:`board.orchestration.reviewgate`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.reviewgate import *  # noqa: F403
    from .orchestration.reviewgate import (
        _RISK_RE as _RISK_RE,
        _git as _git,
        _numstat as _numstat,
        _tool_inputs as _tool_inputs,
        _whole as _whole,
    )

_alias(__name__, "board.orchestration.reviewgate")
