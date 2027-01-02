"""Board's plugin infrastructure (Plugin Host v2), consolidated in one package and loaded lazily.

Layout:
- :mod:`board.plugins.host`       plugin contract, thread-safe registry, discovery, install, lifecycle (was ``board/plugins.py``)
- :mod:`board.plugins.registry`   lazy plugin stand-ins: a plugin's module is imported on first use, never at startup
- :mod:`board.plugins.event_bus`  typed, non-blocking, bounded pub/sub between the host, plugins and the board
- :mod:`board.plugins.routes`     declarative HTTP route mounting for ``/api/plugins*`` and plugin-declared routes
- :mod:`board.plugins.cli`        dynamic CLI generated from self-describing specs (``describe()``)
- :mod:`board.plugins.cogit`      the ``cogit.plugins`` ingress bridge (was ``board/cogit_plugins.py``)
- :mod:`board.plugins.builtin`    built-in plugins (was ``board/plugins_builtin/``)

``import board.plugins`` imports nothing else: every public name of the host (``REGISTRY``, ``PluginRegistry``,
``start_enabled``, ``view`` ...) resolves on first attribute access, so ``board.app`` pays for the plugin host only
when it first uses it. The package forwards attribute writes and deletes to the host module as well, so
``plugins.REGISTRY = PluginRegistry(...)`` or ``mock.patch.object(plugins, "stop_all")`` keep changing the live host,
exactly as they did when the host was the flat module ``board/plugins.py``.
"""
from __future__ import annotations

import importlib
import sys
import types
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .host import *  # noqa: F403  (the static view of the lazily forwarded names)
    from .host import _builtins_loaded, _is_link  # noqa: F401

_SUBMODULES = frozenset({"builtin", "cli", "cogit", "event_bus", "host", "registry", "routes"})


def _host() -> types.ModuleType:
    return importlib.import_module(f"{__name__}.host")


def __getattr__(name: str) -> Any:
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if name in _SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    try:
        return getattr(_host(), name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


def __dir__() -> list[str]:
    return sorted({*globals(), *_SUBMODULES, *dir(_host())})


def _own(name: str, value: Any = None) -> bool:
    """Names the package keeps itself (dunders, its submodules); everything else belongs to the host."""
    return (name.startswith("__") and name.endswith("__")) or name in _SUBMODULES or name.startswith("_PluginsPackage") \
        or isinstance(value, types.ModuleType) or name in {"_SUBMODULES", "_host", "_own"}


class _PluginsPackage(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        if _own(name, value):
            super().__setattr__(name, value)
        else:
            setattr(_host(), name, value)

    def __delattr__(self, name: str) -> None:
        if _own(name) or name in self.__dict__:
            super().__delattr__(name)
        else:
            delattr(_host(), name)


sys.modules[__name__].__class__ = _PluginsPackage
