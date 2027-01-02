"""The board's core surface modules: app, cli, config, payload, quiet, server and web live here.

The board's own code imports them from here (``from .core import config``). The old names stay importable for tests,
scripts and anything outside: board/app.py, board/cli.py, board/config.py, board/payload.py, board/quiet.py and
board/web.py are thin shims that make ``board.<name>`` the very same module object as ``board.core.<name>`` (``alias``
below), so ``from board import config``, ``mock.patch("board.config.X")`` and module-level state keep working.
Importing this package imports nothing else.
"""
import importlib
import sys
import types


def alias(old: str, name: str) -> types.ModuleType:
    """Make sys.modules[old] ("board.<name>") the module board.core.<name>, loading it first, and return it.

    The load goes through the import system, under its own per-module lock for board.core.<name>: threads importing the
    old and the new name at once wait for one another and never run the module twice (tests/test_core_aliases.py)."""
    mod = importlib.import_module(f"{__name__}.{name}")
    sys.modules[old] = mod
    return mod
