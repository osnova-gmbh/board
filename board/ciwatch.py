"""Compatibility import for :mod:`board.orchestration.ciwatch`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.ciwatch import *  # noqa: F403
    from .orchestration.ciwatch import (
        _errors as _errors,
        _failure as _failure,
        _gh as _gh,
        _json as _json,
        _once as _once,
        _owner as _owner,
        _owner_words as _owner_words,
        _pr_backoff as _pr_backoff,
        _pr_next as _pr_next,
        _pr_seen as _pr_seen,
        _q as _q,
        _rest as _rest,
        _running as _running,
        _seen_failures as _seen_failures,
        _thread_prs as _thread_prs,    )

_alias(__name__, "board.orchestration.ciwatch")
