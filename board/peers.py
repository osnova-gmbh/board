"""Moved to board/security/peers.py. This name stays the same module object, so no caller or patch breaks."""
import sys
from typing import TYPE_CHECKING

from .security import peers as _module

if TYPE_CHECKING:       # what the type checker reads; at run time the next line makes this name the moved module itself
    from .security.peers import *  # noqa: F403
    from .security.peers import _linux_parent  # noqa: F401  (a private name board/adopt.py reads)

sys.modules[__name__] = _module
