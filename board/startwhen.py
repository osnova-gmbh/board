"""Compatibility import for :mod:`board.orchestration.startwhen`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.startwhen import *  # noqa: F403
    from .orchestration.startwhen import (
        _ask_gh as _ask_gh,
        _check_prs as _check_prs,
        _drop_events as _drop_events,
        _gh_json as _gh_json,
        _met_now as _met_now,
        _pr_busy as _pr_busy,
        _refs as _refs,    )

_alias(__name__, "board.orchestration.startwhen")
