"""Compatibility import for :mod:`board.orchestration.followups`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.followups import *  # noqa: F403
    from .orchestration.followups import (
        _clip as _clip,
        _detail as _detail,
        _latest as _latest,
        _ref as _ref,
        _sig as _sig,    )

_alias(__name__, "board.orchestration.followups")
