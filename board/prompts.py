"""Compatibility import for :mod:`board.orchestration.prompts`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.prompts import *  # noqa: F403

_alias(__name__, "board.orchestration.prompts")
