"""Compatibility import for :mod:`board.orchestration.orch`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.orch import *  # noqa: F403
    from .orchestration.orch import (
        _orch_sync as _orch_sync,
        _reask_orch as _reask_orch,
    )

_alias(__name__, "board.orchestration.orch")
