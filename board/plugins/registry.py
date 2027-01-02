"""Lazy plugin stand-ins for the Plugin Host registry.

A :class:`LazyPlugin` carries a plugin's static :class:`~board.plugins.host.PluginManifest` and an import target
(``"package.module:Attr"``). The registry lists, toggles, persists and schedules it from the manifest alone; the target
module is imported and the plugin instantiated the first time anything needs the real plugin: ``start`` (an enabled
plugin at its first tick), ``status``/``card`` (the page views it), ``handle_action`` (a route or CLI command),
``handle_webhook`` or any other attribute. A disabled plugin nobody looks at is never imported.

Loading is thread-safe and happens once (double-checked under a per-plugin lock); concurrent first users all get the
same instance. A load failure is remembered and re-raised to every later caller without retrying the import, so a
broken plugin cannot stall the registry lock repeatedly; :meth:`LazyPlugin.reset` clears it (reload).
"""
from __future__ import annotations

import importlib
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from . import event_bus
from .host import PluginContext, PluginManifest

_LOAD_STATS_LOCK = threading.Lock()
LOAD_STATS: dict[str, float] = {}          # plugin id -> seconds its first import + instantiation took


class PluginLoadError(RuntimeError):
    """The plugin behind a lazy stand-in could not be imported or instantiated."""


def resolve_target(target: str) -> Any:
    """Import ``"package.module:Attr"`` (``Attr`` may be dotted) and return the attribute."""
    mod_name, sep, attr = target.partition(":")
    if not sep or not mod_name or not attr:
        raise ValueError(f"lazy plugin target must look like 'package.module:Attr', got {target!r}")
    obj: Any = importlib.import_module(mod_name)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


class LazyPlugin:
    """A registry entry that imports and instantiates its plugin on first use."""

    __slots__ = ("_describe", "_error", "_factory", "_lock", "_plugin", "_target", "manifest")

    def __init__(self, manifest: PluginManifest, target: str | Callable[[], Any], *,
                 describe: Mapping[str, Any] | None = None) -> None:
        if not isinstance(manifest, PluginManifest):
            raise TypeError("manifest must be a PluginManifest")
        self.manifest = manifest               # static: reading it never imports
        self._target = target if isinstance(target, str) else getattr(target, "__qualname__", type(target).__name__)
        self._factory: Callable[[], Any] = (lambda: resolve_target(target)) if isinstance(target, str) else target
        self._lock = threading.Lock()
        self._plugin: Any = None
        self._error: str | None = None
        self._describe = dict(describe) if describe is not None else None

    # -- static facts: never import -----------------------------------------------------------------------------------
    @property
    def loaded(self) -> bool:
        return self._plugin is not None

    @property
    def target(self) -> str:
        return self._target

    def __repr__(self) -> str:
        state = "loaded" if self._plugin is not None else ("failed" if self._error else "lazy")
        return f"<LazyPlugin {self.manifest.id} {state} {self._target}>"

    def describe(self) -> dict[str, Any]:
        """The static operation spec when one was registered (no import), else the loaded plugin's ``describe()``."""
        if self._describe is not None:
            return dict(self._describe)
        fn = getattr(self.load(), "describe", None)
        if not callable(fn):
            raise AttributeError("describe")
        result: dict[str, Any] = fn()
        return result

    @property
    def has_static_describe(self) -> bool:
        return self._describe is not None

    # -- loading --------------------------------------------------------------------------------------------------------
    def load(self) -> Any:
        """The real plugin, importing and instantiating it on the first call."""
        plugin = self._plugin
        if plugin is not None:
            return plugin
        with self._lock:
            if self._plugin is not None:
                return self._plugin
            if self._error is not None:
                raise PluginLoadError(self._error)
            t0 = time.perf_counter()
            try:
                obj = self._factory()
                plugin = obj() if isinstance(obj, type) else obj
                if plugin is None:
                    raise TypeError("plugin factory returned None")
                real = getattr(plugin, "manifest", None)
                if isinstance(real, PluginManifest) and real.id != self.manifest.id:
                    raise ValueError(f"lazy target {self._target} declares id {real.id!r}, expected {self.manifest.id!r}")
            except (Exception, SystemExit) as exc:
                # The card exposes this message. Keep neither plugin text nor traceback frames in the cache.
                self._error = f"plugin {self.manifest.id} failed to load: {type(exc).__name__}"
                raise PluginLoadError(self._error) from None
            if isinstance(real, PluginManifest):
                self.manifest = real               # the loaded plugin's own (webhook_auth, tier, ui_slots ...)
            took = time.perf_counter() - t0
            with _LOAD_STATS_LOCK:
                LOAD_STATS[self.manifest.id] = took
            self._plugin = plugin
        event_bus.emit(event_bus.PLUGIN_LOADED, {"id": self.manifest.id, "seconds": took})
        return plugin

    def reset(self) -> None:
        """Forget a failed load (the next use retries); a loaded plugin stays loaded."""
        with self._lock:
            self._error = None

    # -- the BoardPlugin protocol, delegated (each one is a "first use") ------------------------------------------------
    def start(self, ctx: PluginContext) -> None:
        if self.manifest.on_demand and self._plugin is None:   # nothing to start: the plugin loads at its first real use
            return
        self.load().start(ctx)

    def stop(self, ctx: PluginContext) -> None:
        if self._plugin is None:             # never loaded means never started: nothing to stop, nothing to import
            return
        self._plugin.stop(ctx)

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        if self.manifest.on_demand and self._plugin is None:   # an on-demand plugin has no work to tick until it is used
            return {"ok": True, "idle": True}
        result: dict[str, Any] = self.load().tick(ctx, now)
        return result

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        result: dict[str, Any] = self.load().status(ctx)
        return result

    def card(self, ctx: PluginContext) -> dict[str, Any] | None:
        result: dict[str, Any] | None = self.load().card(ctx)
        return result

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = self.load().handle_action(ctx, action, params)
        return result

    def __getattr__(self, name: str) -> Any:
        # Optional hooks (handle_webhook, recent_events, describe, routes, ...) and plugin-specific attributes.
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.load(), name)


def unwrap(plugin: Any) -> Any:
    """The real plugin behind a stand-in (loading it), or ``plugin`` itself."""
    return plugin.load() if isinstance(plugin, LazyPlugin) else plugin


def is_loaded(plugin: Any) -> bool:
    return plugin.loaded if isinstance(plugin, LazyPlugin) else True


def optional_hook(plugin: Any, name: str) -> Any:
    """``getattr(plugin, name, None)`` that treats a load failure as "no such hook"."""
    try:
        return getattr(plugin, name, None)
    except PluginLoadError:
        return None


def load_stats() -> dict[str, float]:
    with _LOAD_STATS_LOCK:
        return dict(LOAD_STATS)
