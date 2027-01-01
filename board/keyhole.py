"""Moved to board/security/keyhole.py. This name stays the same module object, so no caller or patch breaks."""
import sys
from typing import TYPE_CHECKING

from .security import keyhole as _module

if TYPE_CHECKING:       # what the type checker reads; at run time the next line makes this name the moved module itself
    from .security.keyhole import *  # noqa: F403

sys.modules[__name__] = _module
