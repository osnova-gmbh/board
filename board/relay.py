"""Moved to board/security/relay.py. This name stays the same module object, so no caller or patch breaks."""
import sys
from typing import TYPE_CHECKING

from .security import relay as _module

if TYPE_CHECKING:       # what the type checker reads; at run time the next line makes this name the moved module itself
    from .security.relay import *  # noqa: F403

sys.modules[__name__] = _module
