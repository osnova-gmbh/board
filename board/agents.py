"""Compatibility import for :mod:`board.engines.agents`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .engines.agents import *  # noqa: F403
    from .engines.agents import (
        _CHECKED as _CHECKED,
        _CODEX as _CODEX,
        _CODEX_AT as _CODEX_AT,
        _SID as _SID,
        _VERSIONS as _VERSIONS,
        _as_exe as _as_exe,
        _npm_native as _npm_native,
        _runtime as _runtime,
        _runtime_lock as _runtime_lock,
        _version_key as _version_key,
    )

_alias(__name__, "board.engines.agents")
