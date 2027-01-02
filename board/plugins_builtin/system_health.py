"""System Health plugin: read-only telemetry, cooldown admission, and one status card."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import threading
import time
from typing import Any, Protocol

from .. import config, health
from ..plugins import ADMISSION_CAPABILITY, BasePlugin, PluginContext, PluginManifest


FIRST_SAMPLE_WAIT_S = 2.0


class HealthBackend(Protocol):
    def sample(self, disk_path: Path) -> dict[str, Any]: ...


class BoardHealthBackend:
    def sample(self, disk_path: Path) -> dict[str, Any]:
        return health.sample(disk_path=disk_path)


def admission(report: Mapping[str, Any]) -> tuple[str, str]:
    """("pause" | "limit" | "ok", why) for new local work, from one report. Admission, the card and Supervisor read
    this one decision, so the card never says ready while launches wait."""
    if report.get("stale"):
        age = report.get("age_s")
        why = f"no fresh hardware sample for {age:.0f} s" if isinstance(age, (int, float)) else "no hardware sample yet"
        error = report.get("sample_error")
        return "pause", why + (f" ({error})" if error else "")
    guard = report.get("guard") or {}
    reasons = "; ".join(guard.get("reasons") or [])
    if guard.get("state") == "pause":
        return "pause", reasons
    if guard.get("state") == "warn":
        return "limit", reasons
    return "ok", ""


class SystemHealthPlugin(BasePlugin):
    manifest = PluginManifest(
        id="system-health", name="System Health", version="0.1.0",
        description="CPU, GPU, RAM, swap, disk and load telemetry with automatic cooldown for new local work.",
        default_enabled=True, tick_interval_s=health.SAMPLE_SECONDS,
        capabilities=("system-health", ADMISSION_CAPABILITY, "cards", "events"), source="builtin",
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
        self._persist_error = ""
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
        # data.json is a record for people; protection runs from memory, so a full or read-only disk never stops it
        try:
            ctx.save_data({"sample": report})
            error = ""
        except (OSError, TypeError, ValueError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        with self._lock:
            self._persist_error = error
        return report

    def _first_sample(self, ctx: PluginContext) -> None:
        report = self._record_sample(ctx)
        with self._lock:
            self._state = admission(report)[0]

    def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        with self._lock:
            self._running = True
        # Board starts plugins before it serves: a quick sampler is ready by then, a slow one (PowerShell on a busy PC)
        # finishes in the background while new local work waits for its first reading.
        first = threading.Thread(target=self._first_sample, args=(ctx,), daemon=True, name="system-health-sample")
        first.start()
        first.join(FIRST_SAMPLE_WAIT_S)

    def stop(self, ctx: PluginContext) -> None:
        with self._lock:
            self._running = False

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        report = self._record_sample(ctx)
        state = admission(report)[0]
        with self._lock:
            previous, self._state = self._state, state
        if state != previous:
            ctx.emit_event("cooldown-" + state, "System Health: " + self._headline(report), level="digest", now_s=now)
        return report

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        with self._lock:
            running, persist_error = self._running, self._persist_error
        report = self.monitor.view(self._settings(ctx))
        state, why = admission(report) if running else ("off", "")     # a stopped plugin holds nothing
        return {"ok": True, "running": running, **report, "admission": {"state": state, "reason": why},
                "persist_error": persist_error}

    def local_dispatch_reason(self, active_local: int) -> str:
        """Only cached telemetry; admission may hold store.lock."""
        with self._lock:
            running, ctx = self._running, self._ctx
        if not running or ctx is None or ctx.settings().get("enabled") is False:
            return ""
        report = self.monitor.view(self._settings(ctx))
        state, why = admission(report)
        if state == "pause" or (state == "limit" and active_local > 0):
            return ("hardware check: " if report["stale"] else "hardware cooldown: ") + why
        return ""

    @staticmethod
    def _headline(report: Mapping[str, Any]) -> str:
        state, why = admission(report)
        if state == "pause":
            return "New local work paused: " + why
        if state == "limit":
            return "New local work limited to one run: " + why
        return "Hardware ready for local work"

    @staticmethod
    def _gpu_line(gpu: Mapping[str, Any]) -> str:
        parts = []
        for key, unit in (("temp_c", " C"), ("utilization_pct", "% busy"), ("power_w", " W")):
            value = gpu.get(key)
            parts.append(f"{value:g}{unit}" if isinstance(value, (int, float)) else f"{unit.strip()} unavailable")
        used, total = gpu.get("vram_used_mb"), gpu.get("vram_total_mb")
        vram = f"VRAM {used:.0f} of {total:.0f} MB" if isinstance(used, (int, float)) and isinstance(total, (int, float)) \
            else "VRAM unavailable"
        return f"GPU {gpu.get('index')}: " + ", ".join(parts + [vram])

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        report = self.status(ctx)
        running = report["running"]
        state = report["admission"]["state"]
        values = {"CPU temperature (C)": report.get("cpu_temp_c"), "Free RAM (MB)": report.get("ram_free_mb"),
                  "Free swap (MB)": report.get("swap_free_mb"), "Free disk (MB)": report.get("disk_free_mb"),
                  "Load per CPU": report.get("load_per_cpu")}
        lines = [f"{name}: {value:.1f}" if isinstance(value, (int, float)) else f"{name}: unavailable"
                 for name, value in values.items()]
        # The plugin list shows the first three lines: errors, then the temperatures, then the rest
        details = [prefix + report[key] for key, prefix in (("sample_error", "Last sample failed: "),
                                                             ("persist_error", "Saving plugin data failed: "))
                   if report.get(key)]
        details += lines[:1] + [self._gpu_line(gpu) for gpu in report.get("gpus") or [] if isinstance(gpu, dict)]
        details += lines[1:]
        status = {"pause": "critical", "limit": "warn"}.get(state, "warn" if report["persist_error"] else "ok")
        headline = self._headline(report) + ("; plugin data not saved" if state == "ok" and report["persist_error"] else "")
        return {"pluginId": self.manifest.id, "title": self.manifest.name,
                "status": status if running else "disabled",
                "headline": headline if running else "Off",
                "details": details, "metrics": {**values, "GPUs": len(report.get("gpus") or [])},
                "actions": [{"action": "sample", "label": "Sample now"}], "updatedAt": report.get("sampled_at")}

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action != "sample":
            raise ValueError(f"unknown system-health action: {action}")
        return {"ok": True, **self._record_sample(ctx), "checkedAt": time.time()}
