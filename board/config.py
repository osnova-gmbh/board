"""Compatibility import for :mod:`board.core.config`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .core.config import *  # noqa: F403
    from .core.config import (
        _FOLDER as _FOLDER,
        _INHERITED as _INHERITED,
        _SHIM_JS as _SHIM_JS,
        _refused as _refused,
        _spec as _spec,
    )

_alias(__name__, "board.core.config")
