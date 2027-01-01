"""The board's core surface modules: app, cli, config, payload, quiet, server and web live here (docs/repository-structure.md).

The old names stay importable: board/app.py, board/cli.py, board/config.py, board/payload.py, board/quiet.py and
board/web.py are thin shims that make ``board.<name>`` the very same module object as ``board.core.<name>`` (see
``alias`` below), so ``from board import config``, ``mock.patch("board.config.X")`` and module-level state keep working.
Importing this package imports nothing else.
"""
import importlib.util
import sys
import types


def alias(old: str, name: str) -> types.ModuleType:
    """Make sys.modules[old] ("board.<name>") the module board.core.<name> and return it.

    Called from the shim while the import system holds that shim's own per-module import lock, so two threads importing
    ``board.<name>`` at once never run the module twice. The real module is registered under both names *before* its
    code runs, as a plain import would register it, so an import cycle that reaches ``board.<name>`` mid-way sees the
    partly loaded real module (never the empty shim)."""
    real = f"{__name__}.{name}"
    mod = sys.modules.get(real)
    if mod is None:
        spec = importlib.util.find_spec(real)
        if spec is None or spec.loader is None:
            raise ImportError(f"no module {real}", name=real)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[real] = mod
        sys.modules[old] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(real, None)
            sys.modules.pop(old, None)
            raise
        setattr(sys.modules[__name__], name, mod)
    sys.modules[old] = mod
    return mod
