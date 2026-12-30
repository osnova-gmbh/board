"""Lightweight toggle-on background plugin system for Board.

Combines Obsidian's zero-ceremony manifest + hot toggle + per-plugin ``data.json`` persistence with Pi's deferred
resource startup (registration performs zero background I/O; ``start()`` / idempotent ``stop()`` own runtime resources)
and Board's fail-closed authority (only the authenticated Board page toggles plugins or triggers plugin actions).

Settings persistence:
    ``board-settings.json`` -> ``{"plugins": {"<plugin-id>": {"enabled": true|false, ...}}}``

Per-plugin runtime state:
    ``<DATA>/plugins/<plugin-id>/data.json`` (atomic temp-file replace)
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from . import cleanup, config, events, store

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SETTINGS_WRITE_LOCK = threading.Lock()


def valid_plugin_id(plugin_id: str) -> bool:
    return isinstance(plugin_id, str) and bool(PLUGIN_ID_RE.fullmatch(plugin_id))


@dataclass(frozen=True)
class PluginManifest:
    """Static metadata describing a Board plugin (safe to inspect without starting the plugin)."""

    id: str
    name: str
    version: str
    description: str
    default_enabled: bool = False
    tick_interval_s: float = 60.0
    capabilities: tuple[str, ...] = ()
    source: str = "builtin"

    def __post_init__(self) -> None:
        if not valid_plugin_id(self.id):
            raise ValueError(f"invalid plugin id: {self.id!r}")
        if self.tick_interval_s < 1.0:
            raise ValueError("tick_interval_s must be >= 1.0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "defaultEnabled": self.default_enabled,
            "tickIntervalS": self.tick_interval_s,
            "capabilities": list(self.capabilities),
            "source": self.source,
        }


def _atomic_write_json(path: pathlib.Path, payload: Mapping[str, Any], *, indent: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=indent, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


class PluginContext:
    """Host capabilities injected into a plugin during lifecycle, tick, status, card, and action calls."""

    def __init__(self, plugin_id: str, *, data_root: pathlib.Path | None = None) -> None:
        if not valid_plugin_id(plugin_id):
            raise ValueError(f"invalid plugin id: {plugin_id!r}")
        self.plugin_id = plugin_id
        self._data_root = data_root

    @property
    def data_dir(self) -> pathlib.Path:
        base = self._data_root if self._data_root is not None else config.DATA
        return base / "plugins" / self.plugin_id

    @property
    def data_file(self) -> pathlib.Path:
        return self.data_dir / "data.json"

    def load_data(self) -> dict[str, Any]:
        """Read per-plugin persistent JSON data (Obsidian ``data.json`` pattern); returns ``{}`` when absent/corrupt."""
        try:
            raw = json.loads(self.data_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def save_data(self, data: Mapping[str, Any]) -> None:
        """Atomically persist per-plugin JSON data to ``<DATA>/plugins/<id>/data.json``."""
        _atomic_write_json(self.data_file, data)

    def settings(self) -> dict[str, Any]:
        """Return this plugin's section from ``board-settings.json`` -> ``plugins.<id>``."""
        all_plugins = config.setting("plugins", {})
        if not isinstance(all_plugins, dict):
            return {}
        mine = all_plugins.get(self.plugin_id)
        return dict(mine) if isinstance(mine, dict) else {}

    def emit_event(self, kind: str, text: str, *, level: str = "soon", now_s: float | None = None) -> bool:
        """Record a Board/ORCH event scoped to this plugin."""
        return events.record_event("BOARD", f"plugin:{self.plugin_id}:{kind}", text, level=level, now_s=now_s)

    def log_decision(self, decision: str, message: str, **extra: Any) -> None:
        """Write an entry to Board's decision log without crashing the plugin on I/O errors."""
        try:
            store.log_decision({
                "thread": "BOARD",
                "decision": decision,
                "source": f"plugin:{self.plugin_id}",
                "message": message[:500],
                **extra,
            })
        except Exception as exc:
            print(f"plugins: decision log ({self.plugin_id}): {type(exc).__name__}: {exc}", flush=True)


@runtime_checkable
class BoardPlugin(Protocol):
    """Minimal contract every Board plugin implements."""

    manifest: PluginManifest

    def start(self, ctx: PluginContext) -> None: ...
    def stop(self, ctx: PluginContext) -> None: ...
    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]: ...
    def status(self, ctx: PluginContext) -> dict[str, Any]: ...
    def card(self, ctx: PluginContext) -> dict[str, Any] | None: ...
    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]: ...


class BasePlugin:
    """Optional convenience base class with safe default no-op implementations."""

    manifest: PluginManifest

    def start(self, ctx: PluginContext) -> None:
        return None

    def stop(self, ctx: PluginContext) -> None:
        return None

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        return {"ok": True}

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        return {"ok": True}

    def card(self, ctx: PluginContext) -> dict[str, Any] | None:
        return None

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        raise ValueError(f"plugin {self.manifest.id!r} does not support action {action!r}")


@dataclass
class _PluginRecord:
    plugin: BoardPlugin
    running: bool = False
    started_at: float | None = None
    stopped_at: float | None = None
    last_tick_at: float | None = None
    last_tick_result: dict[str, Any] | None = None
    last_error: str = ""
    tick_count: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


def _read_settings_for_write() -> tuple[dict[str, Any], str]:
    """Read board-settings.json (or its example on first write), refusing to overwrite a broken user file."""
    path = config.SETTINGS_FILE
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {}, f"{path.name} could not be read: {exc}"
        if not isinstance(raw, dict):
            return {}, f"{path.name} must hold a JSON object"
        return raw, ""
    fallback = config.local_file(path)
    if fallback.exists():
        try:
            raw = json.loads(fallback.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}, ""
        return (raw if isinstance(raw, dict) else {}), ""
    return {}, ""


def _persist_plugin_enabled(plugin_id: str, enabled: bool) -> str:
    """Atomically save ``plugins.<plugin_id>.enabled`` in ``board-settings.json``; returns error string or ``''``."""
    with _SETTINGS_WRITE_LOCK:
        raw, err = _read_settings_for_write()
        if err:
            return err
        plugins_cfg = raw.get("plugins")
        if not isinstance(plugins_cfg, dict):
            plugins_cfg = {}
            raw["plugins"] = plugins_cfg
        entry = plugins_cfg.get(plugin_id)
        if not isinstance(entry, dict):
            entry = {}
            plugins_cfg[plugin_id] = entry
        entry["enabled"] = bool(enabled)
        try:
            _atomic_write_json(config.SETTINGS_FILE, raw)
        except OSError as exc:
            return f"could not save {config.SETTINGS_FILE.name}: {exc}"
    return ""


class PluginRegistry:
    """Thread-safe registry managing plugin registration, toggle persistence, lifecycle, ticking, and inspection."""

    def __init__(self, *, data_root: pathlib.Path | None = None) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, _PluginRecord] = {}
        self._data_root = data_root

    def _ctx(self, plugin_id: str) -> PluginContext:
        return PluginContext(plugin_id, data_root=self._data_root)

    def register(self, plugin: BoardPlugin, *, replace: bool = False) -> None:
        manifest = plugin.manifest
        if not isinstance(manifest, PluginManifest):
            raise TypeError("plugin.manifest must be a PluginManifest")
        with self._lock:
            if manifest.id in self._records and not replace:
                raise ValueError(f"plugin already registered: {manifest.id}")
            old = self._records.get(manifest.id)
            if old is not None and old.running:
                self._stop_record_locked(old, time.time())
            self._records[manifest.id] = _PluginRecord(plugin=plugin)

    def unregister(self, plugin_id: str) -> bool:
        with self._lock:
            rec = self._records.pop(plugin_id, None)
            if rec is None:
                return False
            if rec.running:
                self._stop_record_locked(rec, time.time())
            return True

    def get(self, plugin_id: str) -> BoardPlugin | None:
        with self._lock:
            rec = self._records.get(plugin_id)
            return rec.plugin if rec is not None else None

    def list_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._records)

    def is_enabled(self, plugin_id: str) -> bool:
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(plugin_id)
            default_enabled = rec.plugin.manifest.default_enabled
        cfg = self._ctx(plugin_id).settings()
        raw = cfg.get("enabled")
        return raw if isinstance(raw, bool) else default_enabled

    def _start_record_locked(self, rec: _PluginRecord, now: float) -> bool:
        if rec.running:
            return True
        ctx = self._ctx(rec.plugin.manifest.id)
        try:
            rec.plugin.start(ctx)
        except Exception as exc:
            rec.running = False
            rec.last_error = f"start failed: {type(exc).__name__}: {exc}"
            return False
        rec.running = True
        rec.started_at = now
        rec.last_error = ""
        return True

    def _stop_record_locked(self, rec: _PluginRecord, now: float) -> bool:
        if not rec.running:
            return True
        ctx = self._ctx(rec.plugin.manifest.id)
        try:
            rec.plugin.stop(ctx)
        except Exception as exc:
            rec.running = False
            rec.stopped_at = now
            rec.last_error = f"stop failed: {type(exc).__name__}: {exc}"
            return False
        rec.running = False
        rec.stopped_at = now
        return True

    def set_enabled(
        self,
        plugin_id: str,
        enabled: bool,
        *,
        persist: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Toggle a plugin on or off, persisting to ``board-settings.json`` and transitioning lifecycle immediately."""
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        ts = time.time() if now is None else now
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(plugin_id)
            if persist:
                err = _persist_plugin_enabled(plugin_id, enabled)
                if err:
                    raise RuntimeError(err)
            if enabled:
                self._start_record_locked(rec, ts)
            else:
                self._stop_record_locked(rec, ts)
        self._ctx(plugin_id).log_decision(
            "plugin-toggle",
            f"plugin {plugin_id} {'enabled' if enabled else 'disabled'}",
            plugin=plugin_id,
            enabled=enabled,
        )
        return self.describe_one(plugin_id)

    def start_enabled(self, *, now: float | None = None) -> list[str]:
        """Start every registered plugin that is currently enabled in settings."""
        ts = time.time() if now is None else now
        started: list[str] = []
        with self._lock:
            ids = sorted(self._records)
        for pid in ids:
            try:
                enabled = self.is_enabled(pid)
            except KeyError:
                continue
            if not enabled:
                continue
            with self._lock:
                rec = self._records.get(pid)
                if rec is not None and not rec.running and self._start_record_locked(rec, ts):
                    started.append(pid)
        return started

    def stop_all(self, *, now: float | None = None) -> list[str]:
        """Stop every running plugin cleanly (used on Board shutdown/restart)."""
        ts = time.time() if now is None else now
        stopped: list[str] = []
        with self._lock:
            for pid in sorted(self._records):
                rec = self._records[pid]
                if rec.running:
                    self._stop_record_locked(rec, ts)
                    stopped.append(pid)
        return stopped

    def _effective_interval(self, plugin_id: str, default_interval: float) -> float:
        raw = self._ctx(plugin_id).settings().get("tick_interval_s")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 1.0:
            return float(raw)
        return float(default_interval)

    def tick_due(self, *, now: float | None = None, force: bool = False) -> dict[str, Any]:
        """Reconcile enable/disable settings and run due ``tick()`` hooks for enabled plugins.

        Safe to attach directly to ``orch.WATCHES``: skips test boards and respects ``BOARD_PLUGINS=0`` unless
        ``force=True``. Never raises out of a single plugin failure.
        """
        if not force and (cleanup.is_test_data() or os.environ.get("BOARD_PLUGINS") == "0"):
            return {"skipped": "disabled", "ticked": [], "errors": {}}
        ts = time.time() if now is None else now
        ticked: list[str] = []
        errors: dict[str, str] = {}

        with self._lock:
            ids = sorted(self._records)

        for pid in ids:
            with self._lock:
                rec = self._records.get(pid)
                if rec is None:
                    continue
                plugin = rec.plugin
                interval = self._effective_interval(pid, plugin.manifest.tick_interval_s)
            try:
                enabled = self.is_enabled(pid)
            except KeyError:
                continue

            if not enabled:
                with self._lock:
                    rec = self._records.get(pid)
                    if rec is not None and rec.running:
                        self._stop_record_locked(rec, ts)
                continue

            with self._lock:
                rec = self._records.get(pid)
                if rec is None:
                    continue
                if not rec.running and not self._start_record_locked(rec, ts):
                    errors[pid] = rec.last_error
                    continue
                if not force and rec.last_tick_at is not None and ts - rec.last_tick_at < interval:
                    continue

            ctx = self._ctx(pid)
            try:
                result = plugin.tick(ctx, ts)
                with self._lock:
                    rec = self._records.get(pid)
                    if rec is not None:
                        rec.last_tick_at = ts
                        rec.last_tick_result = result if isinstance(result, dict) else {"result": result}
                        rec.tick_count += 1
                        rec.last_error = ""
                ticked.append(pid)
            except Exception as exc:
                err = f"tick failed: {type(exc).__name__}: {exc}"
                with self._lock:
                    rec = self._records.get(pid)
                    if rec is not None:
                        rec.last_tick_at = ts
                        rec.last_error = err
                errors[pid] = err

        return {"ticked": ticked, "errors": errors, "checkedAt": ts}

    def run_action(
        self,
        plugin_id: str,
        action: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch an explicit user-initiated action to an enabled registered plugin."""
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(plugin_id)
            plugin = rec.plugin
        clean_action = str(action or "").strip()
        if not clean_action:
            raise ValueError("action is required")
        if not self.is_enabled(plugin_id):
            raise RuntimeError(f"plugin {plugin_id} is disabled")
        ctx = self._ctx(plugin_id)
        return plugin.handle_action(ctx, clean_action, dict(params or {}))

    def describe_one(self, plugin_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(plugin_id)
            plugin = rec.plugin
            snap = {
                "running": rec.running,
                "startedAt": rec.started_at,
                "stoppedAt": rec.stopped_at,
                "lastTickAt": rec.last_tick_at,
                "tickCount": rec.tick_count,
                "lastError": rec.last_error,
            }
        ctx = self._ctx(plugin_id)
        enabled = self.is_enabled(plugin_id)
        try:
            st = plugin.status(ctx)
        except Exception as exc:
            st = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            card = plugin.card(ctx)
        except Exception as exc:
            card = {
                "pluginId": plugin_id,
                "title": plugin.manifest.name,
                "status": "error",
                "headline": f"Card error: {type(exc).__name__}",
                "details": [str(exc)],
                "metrics": {},
                "actions": [],
            }
        return {
            **plugin.manifest.to_dict(),
            "enabled": enabled,
            **snap,
            "status": st,
            "card": card,
        }

    def view(self, *, plugin_id: str | None = None) -> dict[str, Any]:
        """Read-only overview of registered plugins and their status cards (for ``GET /api/plugins``)."""
        if plugin_id:
            item = self.describe_one(plugin_id)
            cards = [item["card"]] if isinstance(item.get("card"), dict) else []
            return {
                "plugin": item,
                "plugins": [item],
                "cards": cards,
                "summary": {
                    "total": 1,
                    "enabled": 1 if item["enabled"] else 0,
                    "running": 1 if item["running"] else 0,
                },
            }
        items = [self.describe_one(pid) for pid in self.list_ids()]
        cards = [it["card"] for it in items if isinstance(it.get("card"), dict)]
        return {
            "plugins": items,
            "cards": cards,
            "summary": {
                "total": len(items),
                "enabled": sum(1 for it in items if it["enabled"]),
                "running": sum(1 for it in items if it["running"]),
            },
        }


# ---- default module-level registry & builtin wiring -----------------------------------------------------------------

REGISTRY = PluginRegistry()
_builtins_lock = threading.Lock()
_builtins_loaded = False


def ensure_builtins_registered(registry: PluginRegistry | None = None) -> list[str]:
    """Lazily register Board's built-in plugins without starting any background work."""
    global _builtins_loaded
    target = REGISTRY if registry is None else registry
    if target is REGISTRY and _builtins_loaded:
        return target.list_ids()
    with _builtins_lock:
        if target is REGISTRY and _builtins_loaded:
            return target.list_ids()
        from .plugins_builtin.storage_manager import StorageManagerPlugin

        if target.get(StorageManagerPlugin.manifest.id) is None:
            target.register(StorageManagerPlugin())
        if target is REGISTRY:
            _builtins_loaded = True
        return target.list_ids()


def start_enabled(*, now: float | None = None) -> list[str]:
    """Ensure built-ins are registered and start all plugins enabled in ``board-settings.json``."""
    ensure_builtins_registered()
    if cleanup.is_test_data() or os.environ.get("BOARD_PLUGINS") == "0":
        return []
    return REGISTRY.start_enabled(now=now)


def stop_all(*, now: float | None = None) -> list[str]:
    """Stop all running plugins cleanly."""
    return REGISTRY.stop_all(now=now)


def tick() -> dict[str, Any]:
    """Periodic hook registered on ``orch.WATCHES``."""
    ensure_builtins_registered()
    return REGISTRY.tick_due()


def view(*, plugin_id: str | None = None) -> dict[str, Any]:
    ensure_builtins_registered()
    return REGISTRY.view(plugin_id=plugin_id)


def set_enabled(plugin_id: str, enabled: bool, *, persist: bool = True) -> dict[str, Any]:
    ensure_builtins_registered()
    return REGISTRY.set_enabled(plugin_id, enabled, persist=persist)


def run_action(plugin_id: str, action: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    ensure_builtins_registered()
    return REGISTRY.run_action(plugin_id, action, params)
