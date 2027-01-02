"""System Health plugin: read-only telemetry, cooldown admission, and one status card."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import threading
import time
from typing import Any, Protocol

from .. import config, health
from ..plugins import BasePlugin, PluginContext, PluginManifest


class HealthBackend(Protocol):
    def sample(self, disk_path: Path) -> dict[str, Any]: ...


class BoardHealthBackend:
    def sample(self, disk_path: Path) -> dict[str, Any]:
        return health.sample(disk_path=disk_path)


class SystemHealthPlugin(BasePlugin):
    manifest = PluginManifest(
        id="system-health", name="System Health", version="0.1.0",
        description="CPU, GPU, RAM, swap, disk and load telemetry with automatic cooldown for new local work.",
        default_enabled=True, tick_interval_s=health.SAMPLE_SECONDS,
        capabilities=("system-health", "local-admission", "cards", "events"), source="builtin",
        settings_schema={"type": "object", "properties": {
            name: {"type": "number", "minimum": 0, "default": default}
            for name, default in health.DEFAULTS.items()
        }},
    )

    def __init__(self, backend: HealthBackend | None = None) -> None:
        self._backend = backend if backend is not None else BoardHealthBackend()
        self._lock = threading.Lock()
        self._running = False
        self._ctx: PluginContext | None = None
        self._state = "ok"
        self.monitor = health.Monitor(self._sample)

    def _sample(self) -> dict[str, Any]:
        ctx = self._ctx
        return self._backend.sample(ctx.data_dir.parents[1] if ctx is not None else config.DATA)

    def _settings(self, ctx: PluginContext) -> dict[str, Any]:
        raw = config.setting("health_guard", {})
        base = dict(raw) if isinstance(raw, dict) else {}
        base.update({key: value for key, value in ctx.settings().items() if key in health.DEFAULTS})
        return base

    def _record_sample(self, ctx: PluginContext) -> dict[str, Any]:
        self.monitor.refresh()
        report = self.monitor.view(self._settings(ctx))
        ctx.save_data({"sample": report})
        return report

    def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        report = self._record_sample(ctx)
        with self._lock:
            self._running = True
            self._state = report["guard"]["state"]

    def stop(self, ctx: PluginContext) -> None:
        with self._lock:
            self._running = False

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        report = self._record_sample(ctx)
        state = report["guard"]["state"]
        with self._lock:
            previous, self._state = self._state, state
        if state != previous:
            text = self._headline(report)
            ctx.emit_event("cooldown-" + state, "System Health: " + text, level="digest", now_s=now)
        return report

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        with self._lock:
            running = self._running
        report = self.monitor.view(self._settings(ctx))
        return {"ok": True, "running": running, **report}

    def local_dispatch_reason(self, active_local: int) -> str:
        """Only cached telemetry; admission may hold store.lock."""
        with self._lock:
            running, ctx = self._running, self._ctx
        if not running or ctx is None or ctx.settings().get("enabled") is False:
            return ""
        report = self.monitor.view(self._settings(ctx))
        if report["stale"]:
            return "hardware telemetry stale: waiting for a fresh sample"
        guard = report["guard"]
        if guard["state"] == "pause" or (guard["state"] == "warn" and active_local > 0):
            return "hardware cooldown: " + "; ".join(guard["reasons"])
        return ""

    @staticmethod
    def _headline(report: dict[str, Any]) -> str:
        guard = report["guard"]
        if guard["state"] == "pause":
            return "New local work paused: " + "; ".join(guard["reasons"])
        if guard["state"] == "warn":
            return "New local work limited to one run: " + "; ".join(guard["reasons"])
        return "Hardware ready for local work" if report.get("sampled_at") else "No sample yet"

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        report = self.status(ctx)
        running = report["running"]
        state = report["guard"]["state"]
        values = {"CPU temperature (C)": report.get("cpu_temp_c"), "Free RAM (MB)": report.get("ram_free_mb"),
                  "Free swap (MB)": report.get("swap_free_mb"), "Free disk (MB)": report.get("disk_free_mb"),
                  "Load per CPU": report.get("load_per_cpu")}
        details = [f"{name}: {value:.1f}" if isinstance(value, (int, float)) else f"{name}: unavailable"
                   for name, value in values.items()]
        return {"pluginId": self.manifest.id, "title": self.manifest.name,
                "status": ("critical" if state == "pause" else state) if running else "disabled",
                "headline": self._headline(report) if running else "Off",
                "details": details, "metrics": {**values, "GPUs": len(report.get("gpus", []))},
                "actions": [{"action": "sample", "label": "Sample now"}], "updatedAt": report.get("sampled_at")}

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action != "sample":
            raise ValueError(f"unknown system-health action: {action}")
        return {"ok": True, **self._record_sample(ctx), "checkedAt": time.time()}
