"""Compatibility import for :mod:`board.orchestration.adopt`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .orchestration.adopt import *  # noqa: F403
    from .orchestration.adopt import (
        _linux_fd1 as _linux_fd1,
        _message_of as _message_of,    )

_alias(__name__, "board.orchestration.adopt")
