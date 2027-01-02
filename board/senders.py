"""Moved to board/store/senders.py (the persistence modules live under board/store/). This name stays so that every
`from board import senders`, `from .senders import ...` and `mock.patch("board.senders....")` keeps working: at import it puts the
real module in its own place in sys.modules, so both names are one module object (patching either patches both)."""
import sys
from typing import Any

from .store import senders as _module
from .store.senders import *  # noqa: F403  (the public names, typed, for static checkers)


def __getattr__(name: str) -> Any:   # the private names, for static checkers; at run time this module is the real one
    return getattr(_module, name)

sys.modules[__name__] = _module
