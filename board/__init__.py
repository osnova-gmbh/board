"""The board's modules. server.py starts it; see board/core/app.py (board/core/ holds app, cli, config, payload, quiet, server, web).

Layers, lowest first (a module only imports from its own layer's left or from lower layers at import time):
  shapes, config -> store -> textrules, useronly, permissions, prompts -> status, events, brakes
  -> agents, decider, buttons, summaries -> threads, reviews, probes, decisions, orch, runs -> web -> app
The flow modules (threads, reviews, probes, decisions, orch, runs) call each other while the board runs (a run ends,
the engine decides, a message is queued, the next run starts). They import each other as modules and use names only
inside functions, as module.name: so a test patches a name once, in the module that owns it, and every caller sees it.
"""

import sys as _sys
import types as _types


class _Board(_types.ModuleType):
    """`from board import store` (and `from . import store`, `board.store.x`) gives the shared state loaded, at that
    line, as it always did. Importing a module of the persistence package (`from .store import db`: the shims
    board/db.py and the rest, a daemon, a script) does not load it (board/store/__init__.py)."""

    def __getattr__(self, name: str):
        if name in {"orch", "multi_orch", "rounds", "reviews", "reviewgate", "decisions", "decider", "settle"}:
            # Keep existing from-board imports bound to the single plugin module instance.
            module = {"decider": "engine", "settle": "resolution"}.get(name, name)
            import importlib
            return importlib.import_module(
                f".plugins.core.orchestration.{module}", self.__name__)
        if name != "store":
            raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
        import importlib
        store = importlib.import_module(self.__name__ + ".store")
        store._load(store)                # no-op once loaded, or while this thread is loading it
        if type(store) is _types.ModuleType:
            _types.ModuleType.__setattr__(self, "store", store)   # loaded: from now on an ordinary lookup
        return store

    def __setattr__(self, name: str, value) -> None:
        if name == "store" and type(value) is not _types.ModuleType:
            return                        # the import system binding the package before its state is loaded
        _types.ModuleType.__setattr__(self, name, value)


_sys.modules[__name__].__class__ = _Board
