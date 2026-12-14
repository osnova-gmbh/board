"""Compatibility import for :mod:`board.authority.permissions`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .authority.permissions import *  # noqa: F403
    from .authority.permissions import (
        _PS as _PS,
        _SVC as _SVC,
        _VERBS as _VERBS,
        _drop_file as _drop_file,
        _git as _git,
        _route as _route,
        _take_request as _take_request,
    )

_alias(__name__, "board.authority.permissions")
