"""Compatibility import for :mod:`board.orchestration.threads`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.threads import *  # noqa: F403
    from .orchestration.threads import (
        _conv_paths as _conv_paths,
        _folder_key as _folder_key,
    )

_alias(__name__, "board.orchestration.threads")
