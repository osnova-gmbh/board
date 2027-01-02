"""Moved to board/store/db.py (the persistence modules live under board/store/). This name stays so that every
`from board import db`, `from .db import ...` and `mock.patch("board.db....")` keeps working: at import it puts the
real module in its own place in sys.modules, so both names are one module object (patching either patches both)."""
import sys
from typing import Any

from .store import db as _module
from .store.db import *  # noqa: F403  (the public names, typed, for static checkers)


def __getattr__(name: str) -> Any:   # the private names, for static checkers; at run time this module is the real one
    return getattr(_module, name)


if __name__ == "__main__":           # python -m board.db: run the real module's command line
    import runpy
    runpy.run_module("board.store.db", run_name="__main__", alter_sys=True)
else:
    sys.modules[__name__] = _module
