"""Compatibility import for :mod:`board.orchestration.events`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.events import *  # noqa: F403

_alias(__name__, "board.orchestration.events")
