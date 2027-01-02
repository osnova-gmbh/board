"""Fleet built-in plugin: one lazy boundary around federation and VPS fleet provisioning.

The fleet subsystem is federation (``board/federation*.py``: the outbox worker, the changes mirror, quota digests, the
opt-in ``/remote/v1/*`` listener, placing threads on a node) plus fleet provisioning (``board/fleet*.py``: the machine
registry, the provisioner contract, lifecycle and the opt-in autoscaler). Everything outside the subsystem reaches it
through this module, and this module imports none of it at module level: importing the board, opening the plugins page
or reading this plugin's card loads no federation or fleet code. The code loads the first time it is needed: at start
when ``federation.mode`` or ``fleet.autoscale`` turns it on, or when the master's page asks for its nodes.

The boundary is one way: the subsystem imports nothing from ``board/experiments`` (whose local experiment launcher is
also named fleet) or from ``board/keyhole.py``, and this module imports neither.

What turns the subsystem on stays where it was: ``federation.mode`` and ``fleet.autoscale`` in ``board-settings.json``.
The plugin toggle (``plugins.fleet.enabled``, on by default) is an extra off switch: with it off, nothing of the fleet
starts at the board's start, and switching it off stops what runs.

``start_runtime`` and ``stop_runtime`` are idempotent and safe from any thread: one lock orders them, and reads
(``runtime_status``, the card) take no lock and never wait for a start or a stop. The plugin host's toggle hands the
start or stop to one ordered background worker, so a toggle on the page never waits on a listener closing, and it can
start the fleet only on a board whose start already armed it (``boot``: not a canary board).
"""
from __future__ import annotations

import importlib
import pathlib
from concurrent.futures import Future, ThreadPoolExecutor
import sys
import threading
import types
from collections.abc import Mapping
from typing import Any

from ..core import config
from ..plugins import BasePlugin, PluginContext, PluginManifest

PLUGIN_ID = "fleet"
# The modules behind this boundary, loaded only on first use (named here so a test can check none loads early).
FEDERATION_MODULES = ("federation", "federation_crypto", "federation_http", "federation_transport")
PROVISIONING_MODULES = ("fleet", "fleet_autoscale", "fleet_lifecycle")
LAZY_MODULES = FEDERATION_MODULES + PROVISIONING_MODULES

_PKG = __name__.rsplit(".", 2)[0]          # "board"


def _module(name: str) -> types.ModuleType:
    if name not in LAZY_MODULES:
        raise ValueError(f"not a fleet module: {name!r}")
    return importlib.import_module(f"{_PKG}.{name}")


def _loaded(name: str) -> types.ModuleType | None:
    return sys.modules.get(f"{_PKG}.{name}")


def federation() -> types.ModuleType:
    """``board.federation``, imported on first call."""
    return _module("federation")


def provisioning() -> types.ModuleType:
    """``board.fleet`` (machine registry and provisioner contract), imported on first call."""
    return _module("fleet")


def autoscale() -> types.ModuleType:
    """``board.fleet_autoscale``, imported on first call."""
    return _module("fleet_autoscale")


FEDERATION_MODES = ("off", "master", "node")


def federation_mode_of(raw: Any) -> str:
    """This board's place in a fleet as the Settings sheet shows it: "off", "master" (the main board) or "node"."""
    cfg = raw if isinstance(raw, dict) else {}
    mode = str(cfg.get("mode") or "").strip().lower()
    if mode in FEDERATION_MODES:
        return mode
    if not cfg.get("enabled"):
        return "off"
    role = str(cfg.get("role") or "node").strip().lower()
    return "master" if role == "hybrid" else role if role in FEDERATION_MODES else "off"


def plugin_enabled() -> bool:
    """The plugin toggle: on unless ``plugins.fleet.enabled`` is explicitly false."""
    raw = config.setting("plugins", {})
    mine = raw.get(PLUGIN_ID) if isinstance(raw, dict) else None
    return not (isinstance(mine, dict) and mine.get("enabled") is False)


class FleetRuntime:
    """The running fleet subsystem of this board: the federation runtime and the autoscale loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._autoscale_stop: threading.Event | None = None
        self.armed = False                      # set by boot(): the board's start allows the fleet to run here
        self._worker: ThreadPoolExecutor | None = None
        self._worker_lock = threading.Lock()

    def submit(self, fn: Any, *args: Any) -> Future[Any]:
        """Run ``fn`` on the one ordered lifecycle worker (starts and stops happen in the order they were asked)."""
        with self._worker_lock:
            if self._worker is None:
                self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet-lifecycle")
            return self._worker.submit(fn, *args)

    def start(self, data_dir: pathlib.Path | None = None) -> dict[str, bool]:
        """Start what the settings turn on (both already guard themselves on their own settings). Idempotent."""
        with self._lock:
            fed = federation().start_if_enabled() is not None
            if self._autoscale_stop is None or self._autoscale_stop.is_set():
                self._autoscale_stop = autoscale().start_if_enabled(data_dir or config.DATA)
            return {"federation": fed, "autoscale": self._autoscale_running()}

    def stop(self) -> None:
        """Stop the federation runtime and the autoscale loop. Idempotent; loads nothing that was not loaded."""
        with self._lock:
            ev, self._autoscale_stop = self._autoscale_stop, None
            if ev is not None:
                ev.set()
            fed = _loaded("federation")
            if fed is not None:
                fed.stop_active()

    def restart_federation(self) -> Any:
        """Apply a changed ``federation.mode`` at once (stop, then start what the settings now say)."""
        with self._lock:
            fed = federation()
            fed.stop_active()
            return fed.start_if_enabled() if plugin_enabled() else None

    def _autoscale_running(self) -> bool:
        ev = self._autoscale_stop
        return ev is not None and not ev.is_set()

    def status(self) -> dict[str, Any]:
        """What runs now. Takes no lock and imports nothing."""
        fed = _loaded("federation")
        rt = fed.active_runtime() if fed is not None else None
        cfg = getattr(rt, "cfg", None)
        return {
            "enabled": plugin_enabled(),
            "federation": {"running": rt is not None, "role": str(getattr(cfg, "role", "") or "off"),
                           "boardId": str(getattr(cfg, "board_id", "") or "")},
            "autoscale": {"running": self._autoscale_running()},
            "loaded": sorted(m for m in LAZY_MODULES if _loaded(m) is not None),
        }


RUNTIME = FleetRuntime()


def boot(data_dir: pathlib.Path | None = None) -> dict[str, bool]:
    """At the board's start (board/app.py, not on a canary board): arm the plugin toggle and start what is on."""
    RUNTIME.armed = True
    return start_runtime(data_dir)


def start_runtime(data_dir: pathlib.Path | None = None) -> dict[str, bool]:
    """Start the fleet subsystem when its settings and the toggle say so (synchronous, idempotent)."""
    if not plugin_enabled():
        return {"federation": False, "autoscale": False}
    return RUNTIME.start(data_dir)


def stop_runtime() -> None:
    RUNTIME.stop()


def restart_federation() -> Any:
    return RUNTIME.restart_federation()


def runtime_status() -> dict[str, Any]:
    return RUNTIME.status()


class FleetPlugin(BasePlugin):
    """Federation and VPS fleet provisioning, loaded only when used."""

    manifest = PluginManifest(
        id=PLUGIN_ID,
        name="Fleet",
        version="1.0.0",
        description="Federation of boards and VPS fleet provisioning, loaded only when federation or autoscale is on",
        default_enabled=True,
        tick_interval_s=60.0,
        capabilities=("federation", "fleet_provisioning"),
        source="builtin",
    )

    def start(self, ctx: PluginContext) -> None:
        if RUNTIME.armed:                       # the board's own start ran boot(); the host never starts it first
            RUNTIME.submit(start_runtime)

    def stop(self, ctx: PluginContext) -> None:
        RUNTIME.submit(stop_runtime)

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        return {"ok": True, **runtime_status()}

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        st = runtime_status()
        fed, auto = st["federation"], st["autoscale"]
        headline = (f"federation {fed['role']}" if fed["running"] else "federation off") + \
            (" · autoscale on" if auto["running"] else "")
        return {
            "pluginId": PLUGIN_ID,
            "title": self.manifest.name,
            "status": "ok",
            "headline": headline,
            "details": [f"Federation: {'running as ' + fed['role'] if fed['running'] else 'not running'}",
                        f"Autoscale: {'running' if auto['running'] else 'off'}"],
            "metrics": {"federationRunning": int(fed["running"]), "autoscaleRunning": int(auto["running"])},
            "actions": [{"action": "restart_federation", "label": "Restart federation"}] if st["enabled"] else [],
            "updatedAt": None,
        }

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "status":
            return runtime_status()
        if action == "restart_federation":
            RUNTIME.submit(restart_federation)
            return {**runtime_status(), "queued": "restart_federation"}
        if action == "nodes":
            return dict(federation().fleet_view())
        raise ValueError(f"unknown fleet action: {action}")
