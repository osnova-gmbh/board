"""Compatibility import for :mod:`board.orchestration.continuity`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.continuity import *  # noqa: F403
    from .orchestration.continuity import (
        _checked as _checked,
        _cloud_branch as _cloud_branch,
        _git as _git,
        _secs as _secs,
        _stamp as _stamp,    )

_alias(__name__, "board.orchestration.continuity")
