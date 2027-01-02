"""Moved to board/security/peers.py. This name delegates every read, write and delete to that module, so no caller or patch breaks."""
import sys
import importlib
import types
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:       # what the type checker reads
    from .security.peers import *  # noqa: F403
    from .security.peers import _linux_parent  # noqa: F401  (a private name board/adopt.py reads)


class _Alias(types.ModuleType):
    """Thread-safe by having no state: a thread that imports this name while another still runs it holds this very object,
    so it can't be swapped out for the real module (sys.modules replacement would leave that thread a bare shim)."""

    @property
    def __dict__(self) -> dict[str, Any]:       # type: ignore[override]
        """The moved module's namespace: vars(), dir(), import * and pytest's monkeypatch read the module from here."""
        return importlib.import_module("board.security.peers").__dict__

    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module("board.security.peers"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("__"):
            super().__setattr__(name, value)
        else:
            setattr(importlib.import_module("board.security.peers"), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(importlib.import_module("board.security.peers"), name)


sys.modules[__name__].__class__ = _Alias
