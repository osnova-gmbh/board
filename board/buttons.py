"""Compatibility import for :mod:`board.orchestration.buttons`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.buttons import *  # noqa: F403
    from .orchestration.buttons import (
        _RELEASE_CACHE as _RELEASE_CACHE,
        _action_of as _action_of,
        _actions_in as _actions_in,
        _drop_action as _drop_action,
        _drop_sentences as _drop_sentences,
        _git_read as _git_read,
        _is_action as _is_action,
        _latest_answer as _latest_answer,
        _release_check as _release_check,
        _sentences as _sentences,
    )

_alias(__name__, "board.orchestration.buttons")
