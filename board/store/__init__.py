"""The board's persistence package: board/store/.

  core.py     the shared state (store.state, store.lock, saving, the page feed, the decisions log): the body of this
              module, so `from board import store; store.state` is what it always was
  db.py       the SQLite adapter (BoardStore, SqliteBoardStore): every SQL statement of the board, its pragmas and migrations
  backend.py  StoreBackend, the one interface the board opens its database through (SQLite WAL by default; the
              Postgres adapter contract behind BOARD_STORE_BACKEND=postgres)
  threads.py, orders.py, senders.py, ids.py   the thread records, order/decision ids, who sent a message, thread ids

The old flat names (board/db.py, board/threads.py, board/orders.py, board/senders.py, board/thread_ids.py) stay as
shims that are the same module objects, so no caller changes.

When the state loads: `from board import store` (or `from . import store`, `board.store.x`) loads it at that line, as
it always did (board/__init__.py). Importing a module of this package (`from .store import db`, `from board.store.db
import X`, `import board.store.backend`: the shims, a daemon, a script) reads nothing from disk; a reference to this
package obtained that way loads the state on its first attribute read, write or delete. Loading runs core.py in this
module's own namespace, once; from then on this is a plain module again and every access is an ordinary dict lookup.
"""
import sys as _sys
import threading as _threading
import types as _types
from typing import TYPE_CHECKING

if TYPE_CHECKING:                         # what the static checkers see: the state module's names
    from typing import Any

    from .core import *  # noqa: F403

    def __getattr__(name: str) -> Any: ...


_load_lock = _threading.RLock()           # the first reader loads; another thread waits for it (as an import would)
_loading = [False]


def _load(module: _types.ModuleType) -> None:
    with _load_lock:
        if _loading[0] or type(module) is _types.ModuleType:
            return                        # loaded, or this thread is loading it (a module imported by core.py reads it)
        _loading[0] = True
        try:
            import importlib.machinery
            import os
            core = os.path.join(os.path.dirname(__file__), "core.py")
            code = importlib.machinery.SourceFileLoader(__name__ + ".core", core).get_code(__name__ + ".core")  # its .pyc
            if code is None:
                raise ImportError(f"no code in {core}", name=__name__)
            exec(code, module.__dict__)   # noqa: S102  (the package's own source, as an import would run it)
            module.__class__ = _types.ModuleType
        finally:
            _loading[0] = False


class _LazyStore(_types.ModuleType):
    """board.store until the state is loaded: the first attribute access loads it, then this class is dropped."""

    _OWN = frozenset({"backend", "core", "db", "ids", "orders", "senders", "threads"})   # bound by the import system

    def __getattr__(self, name: str):
        if (name.startswith("__") and name.endswith("__")) or name in _LazyStore._OWN:
            # copy, pickle and inspect probe the dunders; `from .store import db` probes a submodule's name before it
            # imports it: neither loads the state
            raise AttributeError(name)
        _load(self)
        try:
            return self.__dict__[name]
        except KeyError:
            raise AttributeError(f"module 'board.store' has no attribute {name!r}") from None

    def __setattr__(self, name: str, value) -> None:
        if name not in _LazyStore._OWN and not name.startswith("__"):
            _load(self)                   # a write before the first read must not be lost when the state loads
        _types.ModuleType.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        _load(self)
        _types.ModuleType.__delattr__(self, name)


_sys.modules[__name__].__class__ = _LazyStore
