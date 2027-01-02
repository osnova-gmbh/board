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

import contextlib
import dataclasses
import importlib.metadata
import importlib.util
import inspect
import json
import math
import os
import pathlib
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import types
import uuid
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .. import config, fsguard
from . import event_bus

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ENTRY_POINT_GROUP = "board.plugins"
LOCAL_DIR_SETTING = "discover_local_dir"          # settings "plugins": {"discover_local_dir": true} turns folder discovery on
RESERVED_IDS = frozenset({LOCAL_DIR_SETTING, "ext"})  # keys/subfolders under plugins that are not plugin ids
BUILTIN_PLUGIN_IDS = frozenset({"agent_runtime", "storage-manager", "morning-pr-report", "fleet", "history", "orchestration", "stats", "experiments"})
LOCAL_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.py$")
PLUGIN_MANIFEST_FILENAME = "plugin.json"
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
ENTRY_ATTR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENTRY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")
MAX_PLUGIN_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_PLUGIN_ARCHIVE_FILES = 500
_IGNORED_COPY_NAMES = frozenset({"__pycache__", ".git", ".DS_Store"})
_INSTALL_LOCK = threading.Lock()


def valid_plugin_id(plugin_id: str) -> bool:
    return isinstance(plugin_id, str) and bool(PLUGIN_ID_RE.fullmatch(plugin_id)) and plugin_id not in RESERVED_IDS


def _plugins_runtime_disabled() -> bool:
    """True when background plugin execution is suppressed (test data dirs unless BOARD_PLUGINS=1, or BOARD_PLUGINS=0)."""
    env = (os.environ.get("BOARD_PLUGINS") or "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return True
    if env in ("1", "true", "yes", "on"):
        return False
    return fsguard.is_test_data()


def _board_version() -> str:
    try:
        return importlib.metadata.version("board")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def _parse_semver_core(version: str) -> tuple[int, int, int]:
    match = SEMVER_RE.fullmatch(version)
    if not match:
        raise ValueError(f"invalid semver version: {version!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _check_min_board_version(min_version: str) -> None:
    if not min_version:
        return
    required = _parse_semver_core(min_version)
    current_str = _board_version()
    match = SEMVER_RE.fullmatch(current_str)
    current = (int(match.group(1)), int(match.group(2)), int(match.group(3))) if match else (0, 1, 0)
    if current < required:
        raise ValueError(f"plugin requires board >= {min_version}, current board version is {current_str}")


def _validate_entry_spec(entry: Any) -> tuple[str, str]:
    """Validate ``<rel_path.py>:<attribute>`` ensuring safe containment inside the plugin directory."""
    if not isinstance(entry, str) or not entry.strip():
        raise ValueError("manifest 'entry' must be a non-empty '<file.py>:<symbol>' string")
    if "\0" in entry or "\\" in entry:
        raise ValueError(f"manifest 'entry' contains illegal characters: {entry!r}")
    if entry.count(":") != 1:
        raise ValueError(f"manifest 'entry' must have the form '<relative_path.py>:<symbol>': {entry!r}")
    mod_rel, attr = entry.split(":", 1)
    if not mod_rel or mod_rel.startswith("/") or mod_rel.endswith("/") or "//" in mod_rel:
        raise ValueError(f"manifest 'entry' module path must be a relative POSIX path: {entry!r}")
    if not mod_rel.endswith(".py"):
        raise ValueError(f"manifest 'entry' module path must end with '.py': {entry!r}")
    segments = mod_rel.split("/")
    for seg in segments:
        if seg in ("", ".", "..") or not ENTRY_SEGMENT_RE.fullmatch(seg):
            raise ValueError(f"manifest 'entry' contains unsafe path segment {seg!r}: {entry!r}")
    if not ENTRY_ATTR_RE.fullmatch(attr) or attr.startswith("__"):
        raise ValueError(f"manifest 'entry' symbol must be a valid public Python identifier: {attr!r}")
    return mod_rel, attr


def _validate_tag_list(raw: Any, field_name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"manifest '{field_name}' must be a list of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not TAG_RE.fullmatch(item):
            raise ValueError(f"manifest '{field_name}' contains invalid item: {item!r}")
        if item not in out:
            out.append(item)
    return out


def validate_manifest(manifest_dict: Any, *, require_entry: bool = True) -> dict[str, Any]:
    """Strictly validate a ``plugin.json`` manifest dictionary and return its normalized form.

    Raises ``ValueError`` on missing required fields, invalid types, bad slugs/semver, or unsafe ``entry`` paths.
    """
    if not isinstance(manifest_dict, Mapping):
        raise ValueError("plugin.json must contain a JSON object")

    raw_id = manifest_dict.get("id")
    if not isinstance(raw_id, str) or not valid_plugin_id(raw_id):
        raise ValueError(f"manifest 'id' must be a lowercase slug (a-z, 0-9, -, _): {raw_id!r}")

    raw_name = manifest_dict.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 120:
        raise ValueError("manifest 'name' must be a non-empty string (<= 120 chars)")

    raw_version = manifest_dict.get("version")
    if not isinstance(raw_version, str) or not SEMVER_RE.fullmatch(raw_version):
        raise ValueError(f"manifest 'version' must be a valid semver string (e.g. '1.0.0'): {raw_version!r}")

    raw_desc = manifest_dict.get("description")
    if not isinstance(raw_desc, str) or not raw_desc.strip() or len(raw_desc.strip()) > 500:
        raise ValueError("manifest 'description' must be a non-empty string (<= 500 chars)")

    raw_entry = manifest_dict.get("entry")
    norm_entry = ""
    if require_entry or raw_entry is not None:
        mod_rel, attr = _validate_entry_spec(raw_entry)
        norm_entry = f"{mod_rel}:{attr}"

    raw_min_ver = manifest_dict.get("min_board_version")
    min_board_version = ""
    if raw_min_ver is not None and raw_min_ver != "":
        if not isinstance(raw_min_ver, str) or not SEMVER_RE.fullmatch(raw_min_ver):
            raise ValueError(f"manifest 'min_board_version' must be a valid semver string: {raw_min_ver!r}")
        min_board_version = raw_min_ver

    raw_interval = manifest_dict.get("tick_interval_s", 60.0)
    if isinstance(raw_interval, bool) or not isinstance(raw_interval, (int, float)):
        raise ValueError("manifest 'tick_interval_s' must be a number >= 1.0")
    tick_interval_s = float(raw_interval)
    if not math.isfinite(tick_interval_s) or tick_interval_s < 1.0:
        raise ValueError("manifest 'tick_interval_s' must be a finite number >= 1.0")

    capabilities = _validate_tag_list(manifest_dict.get("capabilities"), "capabilities")
    permissions = _validate_tag_list(manifest_dict.get("permissions"), "permissions")

    raw_schema = manifest_dict.get("settings_schema")
    settings_schema: dict[str, Any] | None = None
    if raw_schema is not None:
        if not isinstance(raw_schema, dict):
            raise ValueError("manifest 'settings_schema' must be a JSON object")
        try:
            json.dumps(raw_schema)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"manifest 'settings_schema' must be JSON-serializable: {exc}") from exc
        settings_schema = dict(raw_schema)

    out: dict[str, Any] = {
        "id": raw_id,
        "name": raw_name.strip(),
        "version": raw_version,
        "description": raw_desc.strip(),
        "tick_interval_s": tick_interval_s,
        "capabilities": capabilities,
        "permissions": permissions,
        "min_board_version": min_board_version,
        "settings_schema": settings_schema,
    }
    if norm_entry:
        out["entry"] = norm_entry
    return out


def _is_link(path: pathlib.Path) -> bool:
    """True when ``path`` is a symbolic link, Windows junction, or reparse point (False when absent; fail-closed on other errors)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if bool(is_junction()):
                return True
        except OSError:
            return True
    return bool(os.name == "nt" and (getattr(st, "st_file_attributes", 0) & 0x400))


def _resolve_contained(root: pathlib.Path, rel_posix: str) -> pathlib.Path:
    """Resolve ``rel_posix`` strictly inside ``root``, rejecting symlinks/junctions at every step and traversal."""
    if _is_link(root) or not root.is_dir():
        raise ValueError("plugin directory must be a real directory, not a symbolic link")
    real_root = root.resolve()
    cur = root
    for seg in rel_posix.split("/"):
        if seg in ("", ".", ".."):
            raise ValueError(f"unsafe relative path: {rel_posix!r}")
        cur = cur / seg
        if _is_link(cur):
            raise ValueError(f"symbolic links are not allowed inside plugins: {rel_posix!r}")
    real_target = cur.resolve()
    if real_target == real_root or not real_target.is_relative_to(real_root):
        raise ValueError(f"entry path escapes plugin directory: {rel_posix!r}")
    if not real_target.is_file():
        raise FileNotFoundError(f"plugin entry file not found: {rel_posix!r}")
    return real_target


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
    min_board_version: str = ""
    permissions: tuple[str, ...] = ()
    settings_schema: dict[str, Any] | None = None
    tier: str = "optional"                    # Plugin Host v2 metadata (optional, safe defaults)
    webhook_auth: str = "none"
    ui_slots: tuple[str, ...] = ()
    on_demand: bool = False                   # no background work: a lazy stand-in is not loaded to start or tick it

    def __post_init__(self) -> None:
        if not valid_plugin_id(self.id):
            raise ValueError(f"invalid plugin id: {self.id!r}")
        if self.tick_interval_s < 1.0:
            raise ValueError("tick_interval_s must be >= 1.0")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "defaultEnabled": self.default_enabled,
            "tickIntervalS": self.tick_interval_s,
            "capabilities": list(self.capabilities),
            "source": self.source,
        }
        if self.min_board_version:
            out["minBoardVersion"] = self.min_board_version
        if self.permissions:
            out["permissions"] = list(self.permissions)
        if self.settings_schema is not None:
            out["settingsSchema"] = self.settings_schema
        if self.tier != "optional":
            out["tier"] = self.tier
        if self.webhook_auth != "none":
            out["webhookAuth"] = self.webhook_auth
        if self.ui_slots:
            out["uiSlots"] = list(self.ui_slots)
        if self.on_demand:
            out["onDemand"] = True
        return out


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

    def emit_event(self, kind: str, text: str, *, level: str = "soon", now_s: float | None = None,
                   detail: str = "") -> bool:
        """Record a Board/ORCH event scoped to this plugin (``detail``: longer lines sent below the event line)."""
        from .. import events
        name = f"plugin:{self.plugin_id}:{kind}"
        if detail:                                # passed only when given, so older record_event stand-ins still fit
            return events.record_event("BOARD", name, text, level=level, now_s=now_s, detail=detail)
        return events.record_event("BOARD", name, text, level=level, now_s=now_s)

    def log_decision(self, decision: str, message: str, **extra: Any) -> None:
        """Write an entry to Board's decision log without crashing the plugin on I/O errors."""
        try:
            from .. import store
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
    ticking: bool = False                                   # a tick is in flight; a second caller skips instead of overlapping
    extra: dict[str, Any] = field(default_factory=dict)
    # Serializes this plugin's start/stop (and a toggle's save with it). The registry lock is never held while plugin
    # code runs, so a slow start() or stop() blocks only its own plugin, not reads, webhooks or the other plugins.
    lifecycle: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)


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
    with config.SETTINGS_WRITE_LOCK:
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


def _forget_routes(plugin_id: str) -> None:
    """Unmount a plugin's declared HTTP routes, if the router was ever loaded (it is never imported just for this)."""
    routes = sys.modules.get(f"{__package__}.routes")
    if routes is not None:
        routes.forget_plugin_routes(plugin_id)


def _loaded(plugin: Any) -> bool:
    from .registry import is_loaded
    return is_loaded(plugin)


class PluginRegistry:
    """Thread-safe registry managing plugin registration, toggle persistence, lifecycle, ticking, and inspection."""

    def __init__(self, *, data_root: pathlib.Path | None = None) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, _PluginRecord] = {}
        self._data_root = data_root
        self._external: set[str] = set()        # ids found by discovery (entry points, local folder), not built in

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
            self._records[manifest.id] = _PluginRecord(plugin=plugin)
        if old is not None:
            self._stop_record(old, time.time())
            _forget_routes(manifest.id)              # a replaced plugin's mounted handlers must not keep answering

    def unregister(self, plugin_id: str) -> bool:
        with self._lock:
            self._external.discard(plugin_id)
            rec = self._records.pop(plugin_id, None)
            if rec is None:
                return False
        self._stop_record(rec, time.time())
        _forget_routes(plugin_id)
        return True

    def get(self, plugin_id: str) -> BoardPlugin | None:
        """The registered plugin (a lazy built-in is imported here: this is a first use), or ``None``."""
        with self._lock:
            rec = self._records.get(plugin_id)
            plugin = rec.plugin if rec is not None else None
        if plugin is None:
            return None
        from .registry import LazyPlugin, PluginLoadError
        if isinstance(plugin, LazyPlugin):
            try:
                return plugin.load()                        # type: ignore[no-any-return]
            except PluginLoadError:
                return plugin                               # still registered; its load error shows on its card
        return plugin

    def is_loaded(self, plugin_id: str) -> bool:
        """False while a lazily registered plugin's module has not been imported yet."""
        from .registry import is_loaded
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(plugin_id)
            return is_loaded(rec.plugin)

    def registered_manifest(self, plugin_id: str) -> PluginManifest | None:
        """Read registration metadata without importing or constructing the plugin."""
        with self._lock:
            rec = self._records.get(plugin_id)
            return rec.plugin.manifest if rec is not None else None

    def list_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._records)

    def is_enabled(self, plugin_id: str) -> bool:
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(plugin_id)
            if plugin_id == "orchestration":
                return True
            default_enabled = rec.plugin.manifest.default_enabled
        cfg = self._ctx(plugin_id).settings()
        raw = cfg.get("enabled")
        return raw if isinstance(raw, bool) else default_enabled

    def _start_record(self, rec: _PluginRecord, now: float, *, require_enabled: bool = False) -> bool:
        """Start one plugin. Call WITHOUT the registry lock: ``start()`` may block on I/O.

        The caller picked ``rec`` before waiting for its lifecycle lock, so the record is checked again once the lock is
        held: one that was unregistered or replaced meanwhile is never started (it would run with nothing to stop it), and
        with ``require_enabled`` a plugin disabled meanwhile stays stopped.
        """
        with rec.lifecycle:
            with self._lock:
                if rec.running:
                    return True
                if self._records.get(rec.plugin.manifest.id) is not rec:
                    return False
            if require_enabled:
                try:
                    if not self.is_enabled(rec.plugin.manifest.id):
                        return False
                except KeyError:
                    return False
            ctx = self._ctx(rec.plugin.manifest.id)
            try:
                rec.plugin.start(ctx)
            except BaseException as exc:             # plugin code may SystemExit: contain it like any failure
                if isinstance(exc, KeyboardInterrupt):
                    raise
                with self._lock:
                    rec.running = False
                    rec.last_error = f"start failed: {type(exc).__name__}: {exc}"
                return False
            with self._lock:
                rec.running = True
                rec.started_at = now
                rec.last_error = ""
        event_bus.emit(event_bus.PLUGIN_STARTED, {"id": rec.plugin.manifest.id, "at": now})
        return True

    def _stop_record(self, rec: _PluginRecord, now: float) -> bool:
        """Stop one plugin under its own lifecycle lock; call without holding the registry lock."""
        with rec.lifecycle:
            if not rec.running:
                return True
            ctx = self._ctx(rec.plugin.manifest.id)
            try:
                rec.plugin.stop(ctx)
            except BaseException as exc:             # plugin code may SystemExit: contain it like any failure
                if isinstance(exc, KeyboardInterrupt):
                    raise
                with self._lock:
                    rec.running = False
                    rec.stopped_at = now
                    rec.last_error = f"stop failed: {type(exc).__name__}: {exc}"
                return False
            with self._lock:
                rec.running = False
                rec.stopped_at = now
        event_bus.emit(event_bus.PLUGIN_STOPPED, {"id": rec.plugin.manifest.id, "at": now})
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
        if plugin_id == "orchestration" and enabled is False:
            raise ValueError("Board requires orchestration")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        ts = time.time() if now is None else now
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(plugin_id)
        with rec.lifecycle:                          # two toggles of one plugin: saved and applied in one order
            if persist:
                err = _persist_plugin_enabled(plugin_id, enabled)
                if err:
                    raise RuntimeError(err)
            if enabled:
                self._start_record(rec, ts)
            else:
                self._stop_record(rec, ts)
        self._ctx(plugin_id).log_decision(
            "plugin-toggle",
            f"plugin {plugin_id} {'enabled' if enabled else 'disabled'}",
            plugin=plugin_id,
            enabled=enabled,
        )
        event_bus.emit(event_bus.PLUGIN_TOGGLED, {"id": plugin_id, "enabled": enabled, "at": ts})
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
                idle = rec is not None and not rec.running
            if rec is not None and idle and self._start_record(rec, ts, require_enabled=True):
                started.append(pid)
        return started

    def stop_all(self, *, now: float | None = None) -> list[str]:
        """Stop every running plugin cleanly (used on Board shutdown/restart)."""
        ts = time.time() if now is None else now
        stopped: list[str] = []
        with self._lock:
            running = [(pid, self._records[pid]) for pid in sorted(self._records) if self._records[pid].running]
        for pid, rec in running:
            self._stop_record(rec, ts)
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
        if not force and _plugins_runtime_disabled():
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

            with self._lock:
                rec = self._records.get(pid)
                if rec is None:
                    continue
                idle = not rec.running
            if not enabled:
                if not idle:
                    self._stop_record(rec, ts)
                continue
            if idle and not self._start_record(rec, ts, require_enabled=True):
                with self._lock:
                    if rec.last_error:
                        errors[pid] = rec.last_error
                continue
            with self._lock:
                if rec.ticking or (not force and rec.last_tick_at is not None and ts - rec.last_tick_at < interval):
                    continue                      # not due, or another thread is already ticking this plugin
                rec.ticking = True
                claimed = rec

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
                event_bus.emit(event_bus.PLUGIN_TICKED, {"id": pid, "ok": True, "at": ts})
            except BaseException as exc:                 # one plugin's SystemExit must not end the tick loop
                if isinstance(exc, KeyboardInterrupt):
                    raise
                err = f"tick failed: {type(exc).__name__}: {exc}"
                with self._lock:
                    rec = self._records.get(pid)
                    if rec is not None:
                        rec.last_tick_at = ts
                        rec.last_error = err
                errors[pid] = err
                event_bus.emit(event_bus.PLUGIN_TICKED, {"id": pid, "ok": False, "error": err, "at": ts})
            finally:
                with self._lock:
                    claimed.ticking = False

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
        result = plugin.handle_action(ctx, clean_action, dict(params or {}))
        event_bus.emit(event_bus.PLUGIN_ACTION, {"id": plugin_id, "action": clean_action, "at": time.time()})
        return result

    def dispatch_webhook(self, plugin_id: str, headers: Mapping[str, str], raw_body: bytes) -> dict[str, Any]:
        """Deliver one inbound webhook to an enabled, running plugin that verifies it (Plugin Host v2).

        Raises ``KeyError`` (unknown), ``RuntimeError`` (disabled or not running), ``ValueError`` (bad id or body too
        large), ``NotImplementedError`` (no webhook handler) and ``PermissionError`` (no webhook authentication
        declared, or the plugin refused the signature).
        """
        from .cogit import MAX_WEBHOOK_BODY_BYTES

        if not isinstance(plugin_id, str) or not valid_plugin_id(plugin_id):
            raise KeyError(plugin_id)
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(plugin_id)
            plugin, running = rec.plugin, rec.running
        if not self.is_enabled(plugin_id) or not running:
            raise RuntimeError(f"plugin {plugin_id} is disabled")
        body = bytes(raw_body or b"")
        if len(body) > MAX_WEBHOOK_BODY_BYTES:
            raise ValueError("webhook body too large")
        handler = getattr(plugin, "handle_webhook", None)
        if not callable(handler):
            raise NotImplementedError(f"plugin {plugin_id} does not accept webhooks")
        if str(getattr(plugin.manifest, "webhook_auth", "none") or "none") == "none":
            raise PermissionError(f"plugin {plugin_id} declares no webhook authentication")
        result = handler(self._ctx(plugin_id), dict(headers or {}), body)
        return result if isinstance(result, dict) else {"ok": True, "result": result}

    def recent_ingress_events(self, *, plugin_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Recent normalized ingress events kept by ingress plugins, newest last (for ``GET /api/plugins/events``)."""
        limit = max(1, min(500, int(limit)))
        with self._lock:
            if plugin_id is not None and plugin_id not in self._records:
                raise KeyError(plugin_id)
            chosen = [(pid, rec.plugin) for pid, rec in sorted(self._records.items())
                      if plugin_id is None or pid == plugin_id]
        from .registry import is_loaded, optional_hook
        out: list[dict[str, Any]] = []
        for pid, plugin in chosen:
            if plugin_id is None and not is_loaded(plugin):
                continue                                    # a never-loaded plugin holds no events in memory
            reader = optional_hook(plugin, "recent_events")
            if callable(reader):
                out.extend(reader(self._ctx(pid), limit))
        out.sort(key=lambda e: e.get("ingestedAt") or 0)
        return out[-limit:]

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
        snap["loaded"] = _loaded(plugin)                    # after status/card: viewing is a first use
        return {
            **plugin.manifest.to_dict(),
            "enabled": enabled,
            **snap,
            "settings": {k: v for k, v in ctx.settings().items() if k != "enabled"},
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


# ---- discovery, loading, and installation of external plugins -------------------------------------------------------
# Three external sources, all beyond the built-ins (zero .pth hacks, zero sys.path mutation):
#   1. Installed Python packages / wheels declaring ``[project.entry-points."board.plugins"]``
#   2. Standard drop-in directories ``<DATA>/plugins/<plugin-id>/plugin.json`` (auto-discovered, strictly validated)
#   3. Legacy opt-in single files in ``<DATA>/plugins/ext/*.py`` (when ``plugins.discover_local_dir`` is true)
# Neither can break Board: whatever fails validation or loading is reported in ``errors`` and skipped.
# Every discovered or newly installed plugin starts disabled by default (``default_enabled=False``) until enabled.


def plugins_dir(data_dir: pathlib.Path | None = None) -> pathlib.Path:
    base = config.DATA if data_dir is None else pathlib.Path(data_dir)
    return base / "plugins"


def local_plugins_dir(data_dir: pathlib.Path | None = None) -> pathlib.Path:
    return plugins_dir(data_dir) / "ext"


def local_discovery_enabled() -> bool:
    cfg = config.setting("plugins", {})
    return isinstance(cfg, dict) and cfg.get(LOCAL_DIR_SETTING) is True


def _drop_plugin_modules(plugin_id: str, *, nonce: str = "") -> None:
    safe_id = plugin_id.replace("-", "_")
    prefix = f"_board_dropin_{safe_id}" + (f"_{nonce}" if nonce else "")
    for name in [n for n in sys.modules if n == prefix or n.startswith(prefix + ".")]:
        sys.modules.pop(name, None)


def _load_entry_object(
    plugin_id: str,
    plugin_dir: pathlib.Path,
    entry: str,
    *,
    nonce: str = "",
) -> tuple[Any, list[str]]:
    """Load ``<rel_path.py>:<symbol>`` from ``plugin_dir`` via ``spec_from_file_location`` without touching ``sys.path``."""
    mod_rel, attr_name = _validate_entry_spec(entry)
    entry_file = _resolve_contained(plugin_dir, mod_rel)
    real_root = plugin_dir.resolve()

    safe_id = plugin_id.replace("-", "_")
    pkg_name = f"_board_dropin_{safe_id}" + (f"_{nonce}" if nonce else "")
    _drop_plugin_modules(plugin_id, nonce=nonce)

    added_modules: list[str] = []
    try:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(real_root)]
        pkg.__package__ = pkg_name
        sys.modules[pkg_name] = pkg
        added_modules.append(pkg_name)

        rel_parts = mod_rel.split("/")
        cur_pkg = pkg_name
        cur_dir = real_root
        for subdir in rel_parts[:-1]:
            cur_dir = cur_dir / subdir
            cur_pkg = f"{cur_pkg}.{subdir.replace('-', '_')}"
            sub_pkg = types.ModuleType(cur_pkg)
            sub_pkg.__path__ = [str(cur_dir)]
            sub_pkg.__package__ = cur_pkg
            sys.modules[cur_pkg] = sub_pkg
            added_modules.append(cur_pkg)

        stem = pathlib.PurePosixPath(rel_parts[-1]).stem.replace("-", "_")
        mod_name = f"{cur_pkg}.{stem}"
        spec = importlib.util.spec_from_file_location(mod_name, entry_file)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot create module spec for {mod_rel!r}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        added_modules.append(mod_name)
        spec.loader.exec_module(module)
        if not hasattr(module, attr_name):
            raise AttributeError(f"module {mod_rel!r} does not define {attr_name!r}")
        return getattr(module, attr_name), added_modules
    except BaseException:
        for name in reversed(added_modules):
            sys.modules.pop(name, None)
        raise


def _instantiate_plugin(obj: Any, manifest: PluginManifest | None = None) -> Any:
    if inspect.isclass(obj):
        cls_factory: Any = obj
        if manifest is not None:
            try:
                sig = inspect.signature(obj.__init__)
                params = [
                    p for p in list(sig.parameters.values())[1:]
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    and p.default is inspect.Parameter.empty
                ]
                if len(params) == 1:
                    return cls_factory(manifest)
            except (TypeError, ValueError):
                pass
        return cls_factory()
    if callable(obj) and not hasattr(obj, "manifest"):
        if manifest is not None:
            try:
                sig = inspect.signature(obj)
                params = [
                    p for p in sig.parameters.values()
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    and p.default is inspect.Parameter.empty
                ]
                if len(params) == 1:
                    return obj(manifest)
            except (TypeError, ValueError):
                pass
        return obj()
    return obj


def _adopt(obj: Any, source: str, *, manifest_data: Mapping[str, Any] | None = None) -> BoardPlugin:
    """Validate and adopt a plugin offered by an entry point, manifest directory, or legacy local file.

    Always forces ``source`` and ``default_enabled=False`` so discovered plugins never auto-start.
    """
    json_manifest = _json_manifest(manifest_data, source) if manifest_data is not None else None

    plugin = _instantiate_plugin(obj, json_manifest)
    existing = getattr(plugin, "manifest", None)
    if existing is None:
        if json_manifest is None:
            raise TypeError("plugin.manifest must be a PluginManifest")
        plugin.manifest = json_manifest
    else:
        if not isinstance(existing, PluginManifest):
            raise TypeError("plugin.manifest must be a PluginManifest")
        if json_manifest is not None:
            if existing.id != json_manifest.id:
                raise ValueError(
                    f"manifest id mismatch: plugin.json has {json_manifest.id!r}, plugin object has {existing.id!r}"
                )
            plugin.manifest = dataclasses.replace(
                existing,
                name=json_manifest.name,
                version=json_manifest.version,
                description=json_manifest.description,
                tick_interval_s=json_manifest.tick_interval_s,
                capabilities=json_manifest.capabilities or existing.capabilities,
                min_board_version=json_manifest.min_board_version or existing.min_board_version,
                permissions=json_manifest.permissions or existing.permissions,
                settings_schema=(
                    json_manifest.settings_schema
                    if json_manifest.settings_schema is not None
                    else existing.settings_schema
                ),
                source=source,
                default_enabled=False,
            )
        else:
            plugin.manifest = dataclasses.replace(existing, source=source, default_enabled=False)

    if not isinstance(plugin, BoardPlugin):
        raise TypeError("object does not implement the BoardPlugin methods")
    return plugin


def _bundled_entry_point_manifest(loaded_obj: Any) -> dict[str, Any] | None:
    """Optionally load and validate a ``plugin.json`` bundled beside an entry-point plugin's module."""
    mod_name = getattr(loaded_obj, "__module__", None)
    mod = sys.modules.get(mod_name) if isinstance(mod_name, str) else None
    mod_file = getattr(mod, "__file__", None) if mod is not None else None
    if not mod_file:
        return None
    candidate = pathlib.Path(mod_file).resolve().parent / PLUGIN_MANIFEST_FILENAME
    if not candidate.exists() or _is_link(candidate) or not candidate.is_file():
        return None
    raw = json.loads(candidate.read_text(encoding="utf-8"))
    validated = validate_manifest(raw, require_entry=False)
    _check_min_board_version(validated["min_board_version"])
    return validated


def _entry_point_plugins() -> tuple[list[BoardPlugin], dict[str, str]]:
    found: list[BoardPlugin] = []
    errors: dict[str, str] = {}
    try:
        eps = list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
    except Exception as exc:
        return [], {ENTRY_POINT_GROUP: f"{type(exc).__name__}: {exc}"}
    for ep in eps:
        label = f"entry-point:{ep.name}"
        try:
            loaded = ep.load()
            bundled = _bundled_entry_point_manifest(loaded)
            found.append(_adopt(loaded, "entry-point", manifest_data=bundled))
        except BaseException as exc:            # a broken plugin may even SystemExit while importing
            if isinstance(exc, KeyboardInterrupt):
                raise
            errors[label] = f"{type(exc).__name__}: {exc}"
    return found, errors


def _load_directory_plugin(
    plugin_dir: pathlib.Path,
    *,
    expected_id: str | None = None,
    nonce: str = "",
) -> tuple[BoardPlugin, dict[str, Any], list[str]]:
    """Validate ``plugin.json``, safely load its entry module, and return ``(plugin, manifest_dict, loaded_modules)``."""
    validated = _read_directory_manifest(plugin_dir, expected_id=expected_id)
    offered, loaded_mods = _load_entry_object(validated["id"], plugin_dir, validated["entry"], nonce=nonce)
    try:
        plugin = _adopt(offered, "directory", manifest_data=validated)
    except BaseException:
        for name in reversed(loaded_mods):
            sys.modules.pop(name, None)
        raise
    return plugin, validated, loaded_mods


def _read_directory_manifest(plugin_dir: pathlib.Path, *, expected_id: str | None = None) -> dict[str, Any]:
    """Every check a drop-in plugin must pass before it may load (schema, id, Board version, entry path containment and
    no symbolic links), without importing anything: discovery registers the plugin lazily from this."""
    if _is_link(plugin_dir) or not plugin_dir.is_dir():
        raise ValueError("plugin folder is a symbolic link or not a directory")
    manifest_path = plugin_dir / PLUGIN_MANIFEST_FILENAME
    if _is_link(manifest_path):
        raise ValueError("plugin.json must not be a symbolic link")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"missing {PLUGIN_MANIFEST_FILENAME}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"invalid JSON in {PLUGIN_MANIFEST_FILENAME}: {exc}") from exc
    validated = validate_manifest(raw, require_entry=True)
    if expected_id is not None and validated["id"] != expected_id:
        raise ValueError(
            f"manifest id {validated['id']!r} does not match plugin directory name {expected_id!r}"
        )
    _check_min_board_version(validated["min_board_version"])
    mod_rel, _attr = _validate_entry_spec(validated["entry"])
    _resolve_contained(plugin_dir, mod_rel)
    return validated


def _json_manifest(manifest_data: Mapping[str, Any], source: str) -> PluginManifest:
    return PluginManifest(
        id=str(manifest_data["id"]),
        name=str(manifest_data["name"]),
        version=str(manifest_data["version"]),
        description=str(manifest_data["description"]),
        default_enabled=False,
        tick_interval_s=float(manifest_data.get("tick_interval_s", 60.0)),
        capabilities=tuple(manifest_data.get("capabilities") or ()),
        source=source,
        min_board_version=str(manifest_data.get("min_board_version") or ""),
        permissions=tuple(manifest_data.get("permissions") or ()),
        settings_schema=manifest_data.get("settings_schema"),
    )


def _lazy_directory_plugin(plugin_dir: pathlib.Path, plugin_id: str, validated: Mapping[str, Any]) -> BoardPlugin:
    """A drop-in plugin registered from its ``plugin.json`` alone; its entry module is imported on first use."""
    from .registry import LazyPlugin

    def load() -> Any:
        plugin, _validated, _mods = _load_directory_plugin(plugin_dir, expected_id=plugin_id)
        return plugin

    return LazyPlugin(_json_manifest(validated, "directory"), load)  # type: ignore[return-value]


def _directory_plugins(data_root: pathlib.Path | None = None) -> tuple[list[BoardPlugin], dict[str, str]]:
    """Auto-discover standard drop-in plugins at ``<DATA>/plugins/<plugin-id>/plugin.json``.

    Strict validation (manifest schema, directory-id match, path containment, zero symlinks, zero ``sys.path`` edits).
    Directories without ``plugin.json`` (such as built-in ``data.json`` folders or ``ext/``) are skipped quietly.
    """
    found: list[BoardPlugin] = []
    errors: dict[str, str] = {}
    root = plugins_dir(data_root)
    try:
        if not root.exists() and not root.is_symlink():
            return [], {}
        if _is_link(root):
            return [], {f"dir:{root.name}": "plugin folder is a symbolic link"}
        if not root.is_dir():
            return [], {}
        names = sorted(os.listdir(root))
    except OSError as exc:
        return [], {"dir": f"{type(exc).__name__}: {exc}"}

    for name in names:
        if name == "ext" or name.startswith("."):
            continue
        entry_dir = root / name
        label = f"dir:{name}"
        try:
            if _is_link(entry_dir):
                raise ValueError("symbolic links are not loaded")
            if not entry_dir.is_dir():
                continue
            manifest_path = entry_dir / PLUGIN_MANIFEST_FILENAME
            if not manifest_path.exists() and not manifest_path.is_symlink():
                # Runtime data folder (e.g. storage-manager/data.json) without plugin.json
                continue
            if not valid_plugin_id(name):
                raise ValueError(f"invalid plugin directory name: {name!r}")
            validated = _read_directory_manifest(entry_dir, expected_id=name)
            found.append(_lazy_directory_plugin(entry_dir, name, validated))
        except BaseException as exc:
            if isinstance(exc, KeyboardInterrupt):
                raise
            errors[label] = f"{type(exc).__name__}: {exc}"
    return found, errors


def _local_plugins(data_root: pathlib.Path | None = None) -> tuple[list[BoardPlugin], dict[str, str]]:
    """Plugins from <DATA>/plugins/ext/*.py, only when settings "plugins.discover_local_dir" is true. Symbolic links
    (the folder's or a file's), names outside LOCAL_FILE_RE and anything that resolves outside the folder are skipped.
    A file offers PLUGIN (an instance or class) or create_plugin() (a factory)."""
    if not local_discovery_enabled():
        return [], {}
    found: list[BoardPlugin] = []
    errors: dict[str, str] = {}
    root = local_plugins_dir(data_root)
    try:
        if _is_link(root) or not root.is_dir():
            return [], ({f"local:{root.name}": "plugin folder is a symbolic link"} if _is_link(root) else {})
        real_root = root.resolve()
        names = sorted(os.listdir(root))
    except OSError as exc:
        return [], {"local": f"{type(exc).__name__}: {exc}"}
    for name in names:
        if not name.endswith(".py"):
            continue
        label = f"local:{name}"
        path = root / name
        try:
            if not LOCAL_FILE_RE.fullmatch(name):
                raise ValueError("file name must be lowercase letters, digits, - or _")
            if _is_link(path):
                raise ValueError("symbolic links are not loaded")
            real = path.resolve()
            if real.parent != real_root or not real.is_file():
                raise ValueError("file is outside the plugin folder")
            mod_name = f"board_local_plugin_{path.stem.replace('-', '_')}"
            spec = importlib.util.spec_from_file_location(mod_name, real)
            if spec is None or spec.loader is None:
                raise ImportError("cannot load file")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            offered = getattr(module, "PLUGIN", None) or getattr(module, "create_plugin", None)
            if offered is None:
                raise AttributeError("file defines neither PLUGIN nor create_plugin()")
            found.append(_adopt(offered, "local"))
        except BaseException as exc:
            if isinstance(exc, KeyboardInterrupt):
                raise
            errors[label] = f"{type(exc).__name__}: {exc}"
    return found, errors


_discover_lock = threading.Lock()


def discover_external(registry: PluginRegistry | None = None) -> dict[str, Any]:
    """Discover and register external plugins (entry points, ``<DATA>/plugins/<id>/plugin.json``, and opt-in ``ext/``).

    Never replaces an already-registered plugin. Returns ``{"added": [ids], "errors": {source: why}}``.
    """
    target = REGISTRY if registry is None else registry
    data_root = target._data_root
    added: list[str] = []
    errors: dict[str, str] = {}
    with _discover_lock:
        from .cogit import discover_cogit_entry_points   # imports plugins itself: loaded here, not at top

        sources = (
            _entry_point_plugins,
            discover_cogit_entry_points,
            lambda: _directory_plugins(data_root),
            lambda: _local_plugins(data_root),
        )
        for source in sources:
            plugins_found, errs = source()
            errors.update(errs)
            for plugin in plugins_found:
                pid = plugin.manifest.id
                try:
                    if pid in target.list_ids():          # not get(): that would load a lazy plugin
                        raise ValueError(f"plugin id already registered: {pid}")
                    target.register(plugin)
                    with target._lock:
                        target._external.add(pid)
                    added.append(pid)
                except Exception as exc:
                    errors[f"{plugin.manifest.source}:{pid}"] = f"{type(exc).__name__}: {exc}"
    return {"added": added, "errors": errors}


def discover_plugins(registry: PluginRegistry | None = None) -> dict[str, Any]:
    """Discover all external plugins (installed entry points and standard ``<DATA>/plugins/<id>/plugin.json``)."""
    return discover_external(registry)


def reload_external(registry: PluginRegistry | None = None) -> dict[str, Any]:
    """Forget discovered plugins (stopping running ones) and rediscover without restarting Board.

    Plugins enabled in ``board-settings.json`` start again once found; built-ins stay untouched.
    """
    target = REGISTRY if registry is None else registry
    with _discover_lock:
        with target._lock:
            old = sorted(target._external)
    for pid in old:
        target.unregister(pid)
        _drop_plugin_modules(pid)
    found = discover_external(target)
    started: list[str] = []
    if target is not REGISTRY or not _plugins_runtime_disabled():
        started = [pid for pid in target.start_enabled() if pid in found["added"]]
    return {
        "removed": [pid for pid in old if pid not in found["added"]],
        "added": found["added"],
        "started": started,
        "errors": found["errors"],
        "plugins": target.list_ids(),
    }


def reload_plugins(registry: PluginRegistry | None = None) -> dict[str, Any]:
    """Rediscover external plugins without restarting Board."""
    return reload_external(registry)


# ---- installation & removal of drop-in plugins ----------------------------------------------------------------------


def _stage_directory_source(src_dir: pathlib.Path, stage_dir: pathlib.Path) -> None:
    """Copy a local plugin directory into ``stage_dir``, rejecting symlinks, junctions, and special files."""
    if _is_link(src_dir):
        raise ValueError("source plugin directory must not be a symbolic link")
    if not src_dir.is_dir():
        raise FileNotFoundError(f"source plugin directory not found: {src_dir}")
    real_src = src_dir.resolve()
    total_bytes = 0
    file_count = 0

    def _copy_tree(cur_src: pathlib.Path, cur_dst: pathlib.Path) -> None:
        nonlocal total_bytes, file_count
        cur_dst.mkdir(parents=True, exist_ok=True)
        for entry in sorted(os.listdir(cur_src)):
            if entry in _IGNORED_COPY_NAMES or entry.endswith((".pyc", ".pyo")):
                continue
            sp = cur_src / entry
            dp = cur_dst / entry
            if _is_link(sp):
                raise ValueError(f"symbolic links are not allowed in plugin sources: {entry!r}")
            real_sp = sp.resolve()
            if not real_sp.is_relative_to(real_src):
                raise ValueError(f"source path escapes plugin directory: {entry!r}")
            st = os.lstat(sp)
            if stat.S_ISDIR(st.st_mode):
                _copy_tree(sp, dp)
            elif stat.S_ISREG(st.st_mode):
                file_count += 1
                if file_count > MAX_PLUGIN_ARCHIVE_FILES:
                    raise ValueError(f"plugin exceeds maximum file count ({MAX_PLUGIN_ARCHIVE_FILES})")
                total_bytes += st.st_size
                if total_bytes > MAX_PLUGIN_ARCHIVE_BYTES:
                    raise ValueError(f"plugin exceeds maximum size ({MAX_PLUGIN_ARCHIVE_BYTES} bytes)")
                shutil.copyfile(sp, dp)
            else:
                raise ValueError(f"unsupported special file in plugin source: {entry!r}")

    _copy_tree(src_dir, stage_dir)


def _zip_entry_is_symlink_or_special(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    if mode == 0:
        return False
    return mode not in (stat.S_IFREG, stat.S_IFDIR)


def _normalize_zip_rel_parts(filename: str) -> list[str]:
    if "\0" in filename or "\\" in filename:
        raise ValueError(f"archive entry contains illegal characters: {filename!r}")
    if filename.startswith("/") or (len(filename) >= 2 and filename[1] == ":"):
        raise ValueError(f"archive entry uses an absolute or drive-prefixed path: {filename!r}")
    raw_parts = [p for p in filename.split("/") if p != ""]
    for part in raw_parts:
        if part in (".", "..") or ":" in part:
            raise ValueError(f"archive entry attempts path traversal: {filename!r}")
    return raw_parts


def _stage_zip_source(zip_path: pathlib.Path, stage_dir: pathlib.Path) -> None:
    """Safely inspect and extract a ``.zip`` plugin archive into ``stage_dir`` with zero zip-slip or symlinks."""
    if _is_link(zip_path):
        raise ValueError("source plugin archive must not be a symbolic link")
    if not zip_path.is_file():
        raise FileNotFoundError(f"source plugin archive not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"source file is not a valid .zip archive: {zip_path.name}")

    stage_dir.mkdir(parents=True, exist_ok=True)
    real_stage = stage_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("plugin archive is empty")

        parsed: list[tuple[zipfile.ZipInfo, list[str]]] = []
        for info in infos:
            if _zip_entry_is_symlink_or_special(info):
                raise ValueError(f"archive contains forbidden symlink or special file: {info.filename!r}")
            parts = _normalize_zip_rel_parts(info.filename)
            if not parts:
                continue
            if any(p in _IGNORED_COPY_NAMES for p in parts) or parts[-1].endswith((".pyc", ".pyo")):
                continue
            parsed.append((info, parts))

        if not parsed:
            raise ValueError("plugin archive contains no installable files")

        # Support either root-level plugin.json or a single top-level directory containing plugin.json.
        top_names = {parts[0] for _info, parts in parsed}
        has_root_manifest = any(parts == [PLUGIN_MANIFEST_FILENAME] and not info.is_dir() for info, parts in parsed)
        strip_prefix = ""
        if not has_root_manifest:
            if len(top_names) == 1:
                only_top = next(iter(top_names))
                if any(parts == [only_top, PLUGIN_MANIFEST_FILENAME] and not info.is_dir() for info, parts in parsed):
                    strip_prefix = only_top
            if not strip_prefix:
                raise ValueError(f"plugin archive must contain {PLUGIN_MANIFEST_FILENAME} at root or inside a single top-level folder")

        total_bytes = 0
        file_count = 0
        for info, parts in parsed:
            rel_parts = parts[1:] if strip_prefix else parts
            if not rel_parts:
                continue
            dest = stage_dir.joinpath(*rel_parts)
            real_dest = dest.resolve()
            if real_dest == real_stage or not real_dest.is_relative_to(real_stage):
                raise ValueError(f"archive entry escapes target directory: {info.filename!r}")
            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            file_count += 1
            if file_count > MAX_PLUGIN_ARCHIVE_FILES:
                raise ValueError(f"plugin archive exceeds maximum file count ({MAX_PLUGIN_ARCHIVE_FILES})")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_fh, dest.open("wb") as dst_fh:
                while True:
                    chunk = src_fh.read(65536)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > MAX_PLUGIN_ARCHIVE_BYTES:
                        raise ValueError(f"plugin archive exceeds maximum uncompressed size ({MAX_PLUGIN_ARCHIVE_BYTES} bytes)")
                    dst_fh.write(chunk)


def _is_builtin_id(plugin_id: str, registry: PluginRegistry | None = None) -> bool:
    if plugin_id in BUILTIN_PLUGIN_IDS:
        return True
    if registry is not None:
        existing = registry.registered_manifest(plugin_id)
        if existing is not None and existing.source == "builtin":
            return True
    return False


def _resolve_target_registry(
    data_dir: pathlib.Path | None,
    registry: PluginRegistry | None,
) -> tuple[pathlib.Path, PluginRegistry, bool]:
    """Return ``(resolved_data_dir, target_registry, is_temporary_registry)``."""
    if registry is not None:
        base = pathlib.Path(data_dir) if data_dir is not None else (registry._data_root or config.DATA)
        return base, registry, False
    if data_dir is None:
        ensure_builtins_registered()
        return config.DATA, REGISTRY, False
    base = pathlib.Path(data_dir)
    if base.resolve() == config.DATA.resolve():
        ensure_builtins_registered()
        return base, REGISTRY, False
    temp_reg = PluginRegistry(data_root=base)
    ensure_builtins_registered(temp_reg)
    return base, temp_reg, True


def install_plugin(
    source: str | os.PathLike[str],
    *,
    data_dir: pathlib.Path | None = None,
    force: bool = False,
    registry: PluginRegistry | None = None,
) -> dict[str, Any]:
    """Install a standard drop-in plugin from a local directory or ``.zip`` archive into ``<DATA>/plugins/<id>/``.

    Validates ``plugin.json``, enforces safe containment (zero zip-slip/symlinks), verifies the entry loads cleanly,
    refuses overwriting unless ``force=True``, reloads the registry, and keeps the plugin disabled by default.
    """
    src_str = os.fspath(source)
    if not isinstance(src_str, str) or not src_str.strip() or "\0" in src_str:
        raise ValueError("source path must be a non-empty path string")
    if config.is_unc(src_str):
        raise ValueError("UNC network paths are not permitted for plugin installation")
    src_path = pathlib.Path(src_str)
    if not src_path.exists():
        raise FileNotFoundError(f"plugin source not found: {src_path}")

    base_data, target_reg, is_temp = _resolve_target_registry(data_dir, registry)
    root = plugins_dir(base_data)

    with _INSTALL_LOCK:
        if root.exists() or root.is_symlink():
            if _is_link(root) or not root.is_dir():
                raise ValueError("plugins directory must be a real directory, not a symbolic link")
        else:
            root.mkdir(parents=True, exist_ok=True)

        stage_parent = pathlib.Path(tempfile.mkdtemp(prefix=".install-", dir=str(root)))
        stage_dir = stage_parent / "pkg"
        nonce = uuid.uuid4().hex[:10]
        try:
            if src_path.is_dir():
                _stage_directory_source(src_path, stage_dir)
            elif src_path.is_file() and src_path.suffix.lower() == ".zip":
                _stage_zip_source(src_path, stage_dir)
            else:
                raise ValueError("plugin source must be a directory or a .zip archive")

            # Pre-flight validation: verify manifest, min_board_version, contained entry, and BoardPlugin contract.
            _plug, validated, loaded_mods = _load_directory_plugin(stage_dir, nonce=nonce)
            for mod_name in reversed(loaded_mods):
                sys.modules.pop(mod_name, None)

            pid = validated["id"]
            if _is_builtin_id(pid, target_reg):
                raise FileExistsError(f"cannot overwrite built-in plugin: {pid}")

            dest = root / pid
            if _is_link(dest):
                raise ValueError(f"destination path is a symbolic link: {dest}")
            already_installed = (dest / PLUGIN_MANIFEST_FILENAME).exists() or (
                dest.exists() and any(p.name != "data.json" for p in dest.iterdir())
            )
            if already_installed and not force:
                raise FileExistsError(f"plugin {pid!r} is already installed; pass force=True to overwrite")

            # Stop and unload any existing instance before swapping files on disk.
            if target_reg.registered_manifest(pid) is not None:
                target_reg.unregister(pid)
                _drop_plugin_modules(pid)

            preserved_data: bytes | None = None
            existing_data_file = dest / "data.json"
            if existing_data_file.is_file() and not _is_link(existing_data_file):
                preserved_data = existing_data_file.read_bytes()

            if dest.exists():
                shutil.rmtree(dest)
            shutil.move(str(stage_dir), str(dest))
            if preserved_data is not None and not (dest / "data.json").exists():
                (dest / "data.json").write_bytes(preserved_data)
        finally:
            shutil.rmtree(stage_parent, ignore_errors=True)

    reload_plugins(target_reg)
    info = target_reg.describe_one(pid)
    if not is_temp:
        target_reg._ctx(pid).log_decision(
            "plugin-install",
            f"installed plugin {pid} ({validated['version']})",
            plugin=pid,
            version=validated["version"],
            force=bool(force),
        )
    return {
        "id": pid,
        "manifest": validated,
        "path": str(dest),
        "plugin": info,
    }


def uninstall_plugin(plugin_id: str, *, registry: PluginRegistry | None = None) -> dict[str, Any]:
    """Remove a drop-in plugin installed under ``<DATA>/plugins/<id>/``: stop and unload it, delete its folder
    (its ``data.json`` included) and forget its settings. Built-in plugins cannot be uninstalled.

    ``settingsCleared`` is False, with ``settingsError``, when the folder went but ``plugins.<id>`` could not be removed
    from the settings file; uninstalling the same id again then retries only that cleanup."""
    if not isinstance(plugin_id, str) or not valid_plugin_id(plugin_id):
        raise ValueError(f"invalid plugin id: {plugin_id!r}")
    _base, target_reg, _is_temp = _resolve_target_registry(None, registry)
    if _is_builtin_id(plugin_id, target_reg):
        raise ValueError(f"cannot uninstall built-in plugin: {plugin_id}")
    dest = plugins_dir(target_reg._data_root or config.DATA) / plugin_id
    if _is_link(dest):
        raise ValueError(f"plugin folder is a symbolic link: {dest}")
    with _INSTALL_LOCK:
        known = target_reg.registered_manifest(plugin_id) is not None
        if known or dest.is_dir():
            if not (dest / PLUGIN_MANIFEST_FILENAME).is_file():
                raise ValueError(f"{plugin_id} is not an installed drop-in plugin (nothing to remove from disk)")
            target_reg.unregister(plugin_id)
            _drop_plugin_modules(plugin_id)
            shutil.rmtree(dest)
        elif not _settings_hold(plugin_id):
            raise KeyError(plugin_id)
    with config.SETTINGS_WRITE_LOCK:
        settings_error = _forget_settings(plugin_id)
    note = f"uninstalled plugin {plugin_id}" + (f"; its settings remain: {settings_error}" if settings_error else "")
    target_reg._ctx(plugin_id).log_decision("plugin-uninstall", note, plugin=plugin_id)
    out: dict[str, Any] = {"id": plugin_id, "removed": True, "settingsCleared": not settings_error}
    if settings_error:
        out["settingsError"] = settings_error
    return out


def _settings_hold(plugin_id: str) -> bool:
    """True when the settings file still has a ``plugins.<id>`` entry (an uninstall whose cleanup failed)."""
    raw, err = _read_settings_for_write()
    cfg = raw.get("plugins") if not err else None
    return isinstance(cfg, dict) and plugin_id in cfg


def _forget_settings(plugin_id: str) -> str:
    """Drop ``plugins.<id>`` from the settings file; "" when done or nothing was there, else why it could not be."""
    raw, err = _read_settings_for_write()
    if err:
        return err
    cfg = raw.get("plugins")
    if not isinstance(cfg, dict) or plugin_id not in cfg:
        return ""
    del cfg[plugin_id]
    try:
        _atomic_write_json(config.SETTINGS_FILE, raw)
    except OSError as exc:
        return f"could not save {config.SETTINGS_FILE.name}: {exc}"
    return ""


def _matches_schema_type(val: Any, declared: Any) -> bool:
    """Whether a scalar fits a JSON-schema ``type`` (a name or a list of names); unknown type names are not checked."""
    names = declared if isinstance(declared, list) else [declared]
    checks = {
        "string": lambda v: isinstance(v, str),
        "boolean": lambda v: isinstance(v, bool),
        "integer": lambda v: (isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, float) and v.is_integer()),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    }
    known = [checks[n] for n in names if n in checks]
    return True if len(known) != len(names) else any(check(val) for check in known)


def configure_plugin(plugin_id: str, values: Any) -> dict[str, Any]:
    """Save scalar settings for one plugin under ``plugins.<id>`` in ``board-settings.json`` (never ``enabled``).
    When the manifest declares ``settingsSchema.properties``, only those keys are accepted."""
    ensure_builtins_registered()
    manifest = REGISTRY.registered_manifest(plugin_id)
    if manifest is None:
        raise KeyError(plugin_id)
    if not isinstance(values, Mapping) or not values:
        raise ValueError("settings must be a non-empty JSON object")
    schema = manifest.settings_schema
    props = schema.get("properties") if isinstance(schema, dict) else None
    clean: dict[str, Any] = {}
    for key, val in values.items():
        if not isinstance(key, str) or not key or key == "enabled" or len(key) > 80:
            raise ValueError(f"setting name not allowed: {key!r}")
        if isinstance(props, dict) and key not in props:
            raise ValueError(f"{plugin_id} has no setting {key!r}")
        if not (val is None or isinstance(val, (str, int, float, bool))) or (isinstance(val, str) and len(val) > 2000):
            raise ValueError(f"setting {key!r} must be a short string, number, boolean or null")
        declared = props[key].get("type") if isinstance(props, dict) and isinstance(props.get(key), dict) else None
        if val is not None and declared is not None and not _matches_schema_type(val, declared):
            raise ValueError(f"setting {key!r} must be of type {declared}")
        clean[key] = val
    with config.SETTINGS_WRITE_LOCK:
        raw, err = _read_settings_for_write()
        if err:
            raise RuntimeError(err)
        cfg = raw.get("plugins")
        if not isinstance(cfg, dict):
            cfg = raw["plugins"] = {}
        entry = cfg.get(plugin_id)
        if not isinstance(entry, dict):
            entry = cfg[plugin_id] = {}
        for key, val in clean.items():
            if val is None:
                entry.pop(key, None)
            else:
                entry[key] = val
        try:
            _atomic_write_json(config.SETTINGS_FILE, raw)
        except OSError as exc:
            raise RuntimeError(f"could not save {config.SETTINGS_FILE.name}: {exc}") from exc
    REGISTRY._ctx(plugin_id).log_decision("plugin-config", f"plugin {plugin_id} settings saved: {', '.join(sorted(clean))}",
                                          plugin=plugin_id)
    return REGISTRY.describe_one(plugin_id)


TEMPLATE_ASSET_DIR = "plugins/template"
TEMPLATE_FILES = ("plugin.json", "plugin.py", "README.md", "tests/test_plugin.py")
_TEMPLATE_ID, _TEMPLATE_CLASS, _TEMPLATE_NAME = "my-plugin", "MyPlugin", "My Plugin"
_TEMPLATE_DESCRIPTION = "A standard Board plugin template."
_TEMPLATE_TOKENS = re.compile("|".join(re.escape(t) for t in sorted(
    (_TEMPLATE_DESCRIPTION, _TEMPLATE_CLASS, _TEMPLATE_NAME, _TEMPLATE_ID), key=len, reverse=True)))


def _plugin_class_name(plugin_id: str) -> str:
    words = [w for w in re.split(r"[-_]+", plugin_id) if w]
    name = "".join(w[:1].upper() + w[1:] for w in words) + "Plugin"
    return name if name[0].isalpha() else "Plugin" + name


def _clean_text(value: str, field: str, limit: int) -> str:
    text = str(value).strip()
    if not text or len(text) > limit:
        raise ValueError(f"{field} must be a non-empty string (<= {limit} chars)")
    if any(ch in text for ch in '"\\') or any(ord(ch) < 32 for ch in text):
        raise ValueError(f"{field} must be single-line text without quotes or backslashes")
    return text


def init_plugin_template(
    plugin_id: str,
    *,
    target_dir: str | os.PathLike[str] | None = None,
    name: str | None = None,
    description: str | None = None,
    force: bool = False,
) -> pathlib.Path:
    """Scaffold a ready-to-install drop-in plugin from the bundled ``plugins/template`` assets.

    ``target_dir`` is the parent directory (default: the current directory); the plugin is created in
    ``<target_dir>/<plugin_id>``. Refuses reserved/built-in ids, UNC paths and symlinks, and refuses a non-empty
    existing directory unless ``force``. Returns the created directory.
    """
    if not valid_plugin_id(plugin_id) or plugin_id in BUILTIN_PLUGIN_IDS:
        raise ValueError(f"invalid or reserved plugin id: {plugin_id!r} (use a lowercase slug: a-z, 0-9, -, _)")
    display = _clean_text(name if name is not None else " ".join(w.capitalize() for w in re.split(r"[-_]+", plugin_id) if w), "name", 120)
    desc = _clean_text(description if description is not None else f"Board plugin {plugin_id}.", "description", 500)
    parent_str = os.fspath(target_dir) if target_dir is not None else "."
    if not parent_str.strip() or "\0" in parent_str or config.is_unc(parent_str):
        raise ValueError("target directory must be a local path (UNC network paths are not permitted)")
    parent = pathlib.Path(parent_str)
    if _is_link(parent):
        raise ValueError("target directory must not be a symbolic link")
    dest = parent / plugin_id
    if _is_link(dest):
        raise ValueError("plugin directory must not be a symbolic link")
    if dest.exists():
        if not dest.is_dir():
            raise ValueError(f"target exists and is not a directory: {dest}")
        if any(dest.iterdir()) and not force:
            raise FileExistsError(f"target directory is not empty: {dest} (pass --force to overwrite)")

    class_name = _plugin_class_name(plugin_id)
    replacements = {_TEMPLATE_DESCRIPTION: desc, _TEMPLATE_CLASS: class_name, _TEMPLATE_NAME: display, _TEMPLATE_ID: plugin_id}
    rendered: dict[str, str] = {}
    for rel in TEMPLATE_FILES:
        text = config.read_asset_text(f"{TEMPLATE_ASSET_DIR}/{rel}")
        if rel == "plugin.json":
            manifest = json.loads(text)
            manifest.update({"id": plugin_id, "name": display, "description": desc})
            text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
        else:
            text = _TEMPLATE_TOKENS.sub(lambda m: replacements[m.group(0)], text)   # one pass: inserted text is never rewritten
        rendered[rel] = text
    validate_manifest(json.loads(rendered["plugin.json"]))

    for rel in rendered:
        sub = dest
        for seg in rel.split("/")[:-1]:
            sub = sub / seg
            if _is_link(sub):
                raise ValueError(f"symbolic links are not allowed in the target: {sub}")
        if _is_link(dest / rel):
            raise ValueError(f"symbolic links are not allowed in the target: {dest / rel}")
    for rel, text in rendered.items():
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
    return dest


def remove_plugin(
    plugin_id: str,
    *,
    data_dir: pathlib.Path | None = None,
    registry: PluginRegistry | None = None,
) -> dict[str, Any]:
    """Stop, unregister, and remove an installed drop-in plugin from ``<DATA>/plugins/<id>/``.

    Refuses removing built-in plugins (such as ``storage-manager``) or Python entry-point packages.
    """
    if not valid_plugin_id(plugin_id):
        raise ValueError(f"invalid plugin id: {plugin_id!r}")

    base_data, target_reg, is_temp = _resolve_target_registry(data_dir, registry)
    if _is_builtin_id(plugin_id, target_reg):
        raise ValueError(f"cannot remove built-in plugin: {plugin_id}")

    root = plugins_dir(base_data)
    dest = root / plugin_id

    with _INSTALL_LOCK:
        if _is_link(root) or _is_link(dest):
            raise ValueError("refusing to remove a symbolic link plugin path")
        manifest_path = dest / PLUGIN_MANIFEST_FILENAME
        if not manifest_path.is_file():
            existing = target_reg.registered_manifest(plugin_id)
            if existing is not None and existing.source == "entry-point":
                raise ValueError(
                    f"plugin {plugin_id!r} is provided by an installed Python package; uninstall the package instead"
                )
            raise KeyError(plugin_id)

        real_root = root.resolve()
        real_dest = dest.resolve()
        if real_dest.parent != real_root:
            raise ValueError("plugin path escapes plugins directory")

        target_reg.unregister(plugin_id)
        _drop_plugin_modules(plugin_id)
        shutil.rmtree(dest)

    # Clear persisted enabled state if settings file already exists so a future reinstall starts disabled.
    if config.SETTINGS_FILE.exists():
        cfg = config.setting("plugins", {})
        if isinstance(cfg, dict) and isinstance(cfg.get(plugin_id), dict) and cfg[plugin_id].get("enabled") is True:
            _persist_plugin_enabled(plugin_id, False)

    if not is_temp:
        with contextlib.suppress(Exception):
            target_reg._ctx(plugin_id).log_decision(
                "plugin-remove",
                f"removed plugin {plugin_id}",
                plugin=plugin_id,
            )
    return {"id": plugin_id, "removed": True, "path": str(dest)}


# ---- default module-level registry & builtin wiring -----------------------------------------------------------------

REGISTRY = PluginRegistry()
_builtins_lock = threading.Lock()
_builtins_loaded = False


def _register_builtins(target: PluginRegistry, *, only: str | None = None) -> None:
    from .builtin.manifests import BUILTIN_DESCRIBE, BUILTIN_SPECS
    from .registry import LazyPlugin

    have = set(target.list_ids())
    for pid, (manifest, rel_target) in BUILTIN_SPECS.items():
        if pid not in have and (only is None or pid == only):
            target.register(LazyPlugin(manifest, f"{__package__}.{rel_target}", describe=BUILTIN_DESCRIBE.get(pid)))


def start_orchestration(target: PluginRegistry) -> None:
    """Start the core service on fleet and test boards too, without external discovery."""
    with _builtins_lock:
        _register_builtins(target, only="orchestration")
    target.get("orchestration")  # resolve the lazy class outside the registry lock
    with target._lock:
        record = target._records["orchestration"]
    if not target._start_record(record, time.time()):   # plugin code runs outside the registry lock
        raise RuntimeError(record.last_error)


def ensure_builtins_registered(registry: PluginRegistry | None = None) -> list[str]:
    """Lazily register Board's built-in plugins without starting any background work.

    Registration imports no built-in plugin module: each one is a :class:`~board.plugins.registry.LazyPlugin` whose
    module is imported the first time the plugin is started, viewed or asked for an action."""
    global _builtins_loaded
    target = REGISTRY if registry is None else registry
    if target is REGISTRY and _builtins_loaded:
        return target.list_ids()
    with _builtins_lock:
        if target is REGISTRY and _builtins_loaded:
            return target.list_ids()
        _register_builtins(target)
        if target is REGISTRY:
            _builtins_loaded = True
            try:
                for why in discover_external(target)["errors"].values():
                    print(f"plugins: skipped a discovered plugin: {why}", flush=True)
            except Exception as exc:                 # discovery never stops Board from starting
                print(f"plugins: discovery failed: {type(exc).__name__}: {exc}", flush=True)
        return target.list_ids()


def start_enabled(*, now: float | None = None) -> list[str]:
    """Ensure built-ins are registered and start all plugins enabled in ``board-settings.json``."""
    ensure_builtins_registered()
    if _plugins_runtime_disabled():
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


def reload() -> dict[str, Any]:
    """Rediscover external plugins (``POST /api/plugins/reload``)."""
    ensure_builtins_registered()
    return reload_external()


def run_action(plugin_id: str, action: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    ensure_builtins_registered()
    return REGISTRY.run_action(plugin_id, action, params)


def dispatch_webhook(plugin_id: str, headers: Mapping[str, str], raw_body: bytes) -> dict[str, Any]:
    ensure_builtins_registered()
    return REGISTRY.dispatch_webhook(plugin_id, headers, raw_body)


def recent_ingress_events(*, plugin_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    ensure_builtins_registered()
    return REGISTRY.recent_ingress_events(plugin_id=plugin_id, limit=limit)
