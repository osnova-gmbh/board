"""Storage Manager built-in plugin prototype.

Wraps and delegates to Board's existing storage/housekeeping primitives (``board/storage.py``,
``board/housekeeping.py``, ``board/diskjobs.py``, ``board/memjobs.py``) behind a clean ``StorageBackend`` adapter
boundary so the core storage engine can move into ``osnova-gmbh/cogit-library`` (``cogit_storage``) with zero changes
to Board's plugin host or HTTP API.

Key features:
- Toggle-on by default (``default_enabled=False``): zero background scans until enabled by the user.
- Cheap growth-over-size free-space sampler (``statfs`` on each 60 s tick, stored in a compact ring buffer in
  ``<DATA>/plugins/storage-manager/data.json``).
- Fast-drop alerts (1 h / 24 h free-space drop thresholds -> rate-limited ORCH events) alongside threshold-based
  ``storage.pressure_watch_tick()``.
- Safe user-triggered actions (``sample``, ``inventory``, ``cleanup`` defaulting to ``dry_run=True``,
  ``housekeeping_view``, ``housekeeping_run`` defaulting to ``dry=True``).
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import pathlib
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any, Protocol, runtime_checkable

from .. import diskjobs, housekeeping, memjobs, storage
from ..plugins import BasePlugin, PluginContext, PluginManifest

GIB = 1024 ** 3
DEFAULT_DROP_1H_GB = 5.0
DEFAULT_DROP_24H_GB = 15.0
DEFAULT_ALERT_COOLDOWN_S = 1800.0
DEFAULT_RETENTION_S = 14 * 86400.0
MAX_RING_SAMPLES = 2016  # bounded ring buffer so data.json stays a few KB


@runtime_checkable
class StorageBackend(Protocol):
    """Adapter boundary between Board's Storage Manager plugin and the underlying storage engine.

    When ``cogit_storage`` (from ``osnova-gmbh/cogit-library``) is installed and exposes ``create_board_backend``,
    ``resolve_storage_backend()`` selects it automatically; otherwise ``BoardStorageBackend`` delegates directly to
    ``board.storage`` / ``board.housekeeping`` / ``board.diskjobs`` / ``board.memjobs``.
    """

    backend_name: str

    def disk_pressure(
        self,
        paths: Iterable[pathlib.Path] | None = None,
        *,
        policy: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]: ...

    def inventory(
        self,
        *,
        categories: Iterable[str] | None = None,
        pressure_override: str | None = None,
        policy_override: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]: ...

    def prune(
        self,
        *,
        dry_run: bool = True,
        categories: Iterable[str] | None = None,
        pressure_override: str | None = None,
        policy_override: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]: ...

    def pressure_watch_tick(
        self,
        now: float | None = None,
        *,
        force: bool = False,
        paths: Iterable[pathlib.Path] | None = None,
        policy_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def housekeeping_view(self, data: pathlib.Path | None = None) -> dict[str, Any]: ...
    def housekeeping_run(self, name: str, *, dry: bool = True) -> dict[str, Any]: ...
    def housekeeping_jobs(self) -> tuple[str, ...]: ...


class BoardStorageBackend:
    """Built-in backend delegating directly to Board's existing storage and housekeeping modules."""

    backend_name = "board_builtin"

    def disk_pressure(
        self,
        paths: Iterable[pathlib.Path] | None = None,
        *,
        policy: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        return storage.disk_pressure(paths, policy=policy, now=now)

    def inventory(
        self,
        *,
        categories: Iterable[str] | None = None,
        pressure_override: str | None = None,
        policy_override: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        return storage.inventory(
            categories=categories,
            pressure_override=pressure_override,
            policy_override=policy_override,
            now=now,
        )

    def prune(
        self,
        *,
        dry_run: bool = True,
        categories: Iterable[str] | None = None,
        pressure_override: str | None = None,
        policy_override: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        return storage.prune(
            dry_run=dry_run,
            categories=categories,
            pressure_override=pressure_override,
            policy_override=policy_override,
            now=now,
        )

    def pressure_watch_tick(
        self,
        now: float | None = None,
        *,
        force: bool = False,
        paths: Iterable[pathlib.Path] | None = None,
        policy_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return storage.pressure_watch_tick(
            now=now,
            force=force,
            paths=paths,
            policy_override=policy_override,
        )

    def housekeeping_view(self, data: pathlib.Path | None = None) -> dict[str, Any]:
        return housekeeping.view(data)

    def housekeeping_run(self, name: str, *, dry: bool = True) -> dict[str, Any]:
        return housekeeping.run(name, dry=dry)

    def housekeeping_jobs(self) -> tuple[str, ...]:
        # Expose all registered housekeeping jobs (spanning storage/disk, diskjobs, and memjobs)
        known = list(housekeeping.BY_NAME)
        for extra in (*diskjobs.JOBS, *memjobs.JOBS):
            if extra not in known:
                known.append(extra)
        return tuple(known)


def resolve_storage_backend() -> StorageBackend:
    """Prefer optional ``cogit_storage`` package from ``cogit-library`` when installed, else use Board's built-in backend."""
    forced = (os.environ.get("BOARD_STORAGE_BACKEND") or "").strip().lower()
    if forced != "board" and importlib.util.find_spec("cogit_storage") is not None:
        try:
            mod = importlib.import_module("cogit_storage")
            factory = getattr(mod, "create_board_backend", None)
            if callable(factory):
                candidate = factory(
                    storage_module=storage,
                    housekeeping_module=housekeeping,
                    diskjobs_module=diskjobs,
                    memjobs_module=memjobs,
                )
                if isinstance(candidate, StorageBackend):
                    return candidate
        except Exception as exc:
            print(f"storage-manager: cogit_storage backend unavailable, falling back: {type(exc).__name__}: {exc}", flush=True)
    return BoardStorageBackend()


def _float_cfg(cfg: Mapping[str, Any], key: str, default: float, *, lo: float = 0.0) -> float:
    val = cfg.get(key)
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")):
        return default
    return max(lo, num)


def _compute_delta(samples: list[dict[str, Any]], now: float, window_s: float) -> int | None:
    """Return ``latest_free - baseline_free`` over ``window_s`` (negative = disk space shrank), or ``None`` if too few."""
    if len(samples) < 2:
        return None
    latest = samples[-1]
    target_ts = now - window_s
    # Pick the oldest sample within the window (or the sample closest to target_ts at/before it)
    baseline: dict[str, Any] | None = None
    for s in samples[:-1]:
        ts = float(s.get("ts") or 0.0)
        if ts <= target_ts:
            baseline = s
        elif baseline is None:
            baseline = s
            break
    if baseline is None:
        return None
    return int(latest.get("minFreeBytes") or 0) - int(baseline.get("minFreeBytes") or 0)


def _prune_samples(samples: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    cutoff = now - DEFAULT_RETENTION_S
    kept = [s for s in samples if isinstance(s, dict) and float(s.get("ts") or 0.0) >= cutoff]
    if len(kept) > MAX_RING_SAMPLES:
        kept = kept[-MAX_RING_SAMPLES:]
    return kept


class StorageManagerPlugin(BasePlugin):
    """Toggle-on Board plugin for disk-pressure monitoring, growth tracking, safe cleanup, and housekeeping status."""

    manifest = PluginManifest(
        id="storage-manager",
        name="Storage Manager",
        version="0.1.0",
        description=(
            "Watches free-space trends (growth over size), runs bounded disk-pressure guards, and exposes "
            "safe storage cleanup and housekeeping jobs through one card."
        ),
        default_enabled=False,
        tick_interval_s=60.0,
        capabilities=("storage", "growth-watch", "housekeeping", "cards", "events"),
        source="builtin",
    )

    def __init__(self, backend: StorageBackend | None = None) -> None:
        self._backend: StorageBackend = backend if backend is not None else resolve_storage_backend()
        self._lock = threading.Lock()
        self._running = False
        self._last_pressure: dict[str, Any] | None = None
        self._last_growth: dict[str, Any] = {"change1hBytes": None, "change24hBytes": None, "sampleCount": 0}
        self._last_alert_at = 0.0

    @property
    def backend(self) -> StorageBackend:
        return self._backend

    def _record_sample(self, ctx: PluginContext, now: float) -> tuple[dict[str, Any], dict[str, Any]]:
        pressure = self._backend.disk_pressure(now=now)
        data = ctx.load_data()
        raw_samples = data.get("samples")
        samples: list[dict[str, Any]] = list(raw_samples) if isinstance(raw_samples, list) else []
        samples.append({
            "ts": round(now, 3),
            "minFreeBytes": int(pressure.get("minFreeBytes") or 0),
            "minFreeGb": float(pressure.get("minFreeGb") or 0.0),
            "level": str(pressure.get("level") or "ok"),
        })
        samples = _prune_samples(samples, now)
        d1h = _compute_delta(samples, now, 3600.0)
        d24h = _compute_delta(samples, now, 86400.0)
        growth = {
            "change1hBytes": d1h,
            "change1hGb": round(d1h / float(GIB), 2) if d1h is not None else None,
            "change24hBytes": d24h,
            "change24hGb": round(d24h / float(GIB), 2) if d24h is not None else None,
            "sampleCount": len(samples),
            "updatedAt": now,
        }
        data["samples"] = samples
        data["lastPressure"] = pressure
        data["lastGrowth"] = growth
        ctx.save_data(data)
        with self._lock:
            self._last_pressure = pressure
            self._last_growth = growth
        return pressure, growth

    def start(self, ctx: PluginContext) -> None:
        now = time.time()
        data = ctx.load_data()
        with self._lock:
            self._running = True
            self._last_alert_at = float(data.get("lastAlertAt") or 0.0)
        self._record_sample(ctx, now)

    def stop(self, ctx: PluginContext) -> None:
        with self._lock:
            self._running = False

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        cfg = ctx.settings()
        pressure, growth = self._record_sample(ctx, now)
        watch_res = self._backend.pressure_watch_tick(now=now)

        drop_1h_gb = _float_cfg(cfg, "drop_1h_gb", DEFAULT_DROP_1H_GB, lo=0.0)
        drop_24h_gb = _float_cfg(cfg, "drop_24h_gb", DEFAULT_DROP_24H_GB, lo=0.0)
        cooldown_s = _float_cfg(cfg, "alert_cooldown_s", DEFAULT_ALERT_COOLDOWN_S, lo=0.0)

        fast_drop_reason = ""
        d1h_gb = growth.get("change1hGb")
        d24h_gb = growth.get("change24hGb")
        if drop_1h_gb > 0 and isinstance(d1h_gb, (int, float)) and d1h_gb <= -drop_1h_gb:
            fast_drop_reason = f"free space fell {abs(d1h_gb):.2f} GB in the last hour ({pressure['minFreeGb']:.2f} GB left)"
        elif drop_24h_gb > 0 and isinstance(d24h_gb, (int, float)) and d24h_gb <= -drop_24h_gb:
            fast_drop_reason = f"free space fell {abs(d24h_gb):.2f} GB in the last 24h ({pressure['minFreeGb']:.2f} GB left)"

        alerted = False
        if fast_drop_reason:
            with self._lock:
                should_alert = now - self._last_alert_at >= cooldown_s
                if should_alert:
                    self._last_alert_at = now
            if should_alert:
                alerted = ctx.emit_event("fast-drop", f"Storage Manager: {fast_drop_reason}", level="now", now_s=now)
                data = ctx.load_data()
                data["lastAlertAt"] = now
                data["lastAlertReason"] = fast_drop_reason
                ctx.save_data(data)

        return {
            "backend": self._backend.backend_name,
            "level": pressure.get("level", "ok"),
            "minFreeGb": pressure.get("minFreeGb", 0.0),
            "growth": growth,
            "pressureWatch": watch_res,
            "fastDropAlert": alerted,
            "fastDropReason": fast_drop_reason,
        }

    def _housekeeping_summary(self) -> dict[str, Any]:
        try:
            view = self._backend.housekeeping_view()
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}", "total": 0, "enabled": 0, "jobs": []}
        jobs = view.get("jobs") if isinstance(view, dict) else []
        safe_jobs = [
            {
                "name": j.get("name"),
                "title": j.get("title"),
                "kind": j.get("kind"),
                "on": bool(j.get("on")),
                "lastRun": j.get("lastRun"),
            }
            for j in (jobs if isinstance(jobs, list) else [])
            if isinstance(j, dict)
        ]
        return {
            "total": len(safe_jobs),
            "enabled": sum(1 for j in safe_jobs if j["on"]),
            "jobs": safe_jobs,
        }

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        with self._lock:
            pressure = self._last_pressure
            growth = dict(self._last_growth)
            running = self._running
        if pressure is None:
            saved = ctx.load_data()
            if isinstance(saved.get("lastPressure"), dict):
                pressure = saved["lastPressure"]
            else:
                pressure = self._backend.disk_pressure()
            if isinstance(saved.get("lastGrowth"), dict):
                growth = dict(saved["lastGrowth"])
        hk = self._housekeeping_summary()
        return {
            "ok": True,
            "backend": self._backend.backend_name,
            "running": running,
            "pressure": pressure,
            "growth": growth,
            "housekeeping": hk,
            "categories": list(storage.CATEGORIES),
        }

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        st = self.status(ctx)
        pressure = st.get("pressure") or {}
        growth = st.get("growth") or {}
        hk = st.get("housekeeping") or {}
        level = str(pressure.get("level") or "ok")
        free_gb = float(pressure.get("minFreeGb") or 0.0)
        free_pct = float(pressure.get("minFreePct") or 0.0)
        running = bool(st.get("running"))

        d24 = growth.get("change24hGb")
        trend = f" ({d24:+.2f} GB / 24h)" if isinstance(d24, (int, float)) else ""
        card_status = level if running else "disabled"
        headline = (
            f"{free_gb:.1f} GB free ({free_pct:.0f}%){trend}"
            if running
            else f"Off · {free_gb:.1f} GB free ({free_pct:.0f}%)"
        )
        details = [
            f"Backend: {st['backend']}",
            f"Housekeeping jobs enabled: {hk.get('enabled', 0)}/{hk.get('total', 0)}",
            f"Growth samples tracked: {growth.get('sampleCount', 0)}",
        ]
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": card_status,
            "headline": headline,
            "details": details,
            "metrics": {
                "minFreeGb": free_gb,
                "minFreePct": free_pct,
                "change1hGb": growth.get("change1hGb"),
                "change24hGb": d24,
                "housekeepingEnabled": hk.get("enabled", 0),
                "housekeepingTotal": hk.get("total", 0),
                "backend": st["backend"],
            },
            "actions": [
                {"action": "sample", "label": "Sample now"},
                {"action": "inventory", "label": "Inspect storage"},
                {"action": "cleanup", "label": "Dry-run cleanup", "params": {"dry_run": True}},
            ],
            "updatedAt": pressure.get("checkedAt"),
        }

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "sample":
            pressure, growth = self._record_sample(ctx, time.time())
            return {"ok": True, "backend": self._backend.backend_name, "pressure": pressure, "growth": growth}

        if action == "inventory":
            cats = _validate_categories(params)
            pressure_arg = _validate_pressure(params.get("pressure"))
            return self._backend.inventory(categories=cats, pressure_override=pressure_arg)

        if action == "cleanup":
            raw_dry = params.get("dry_run", True)
            if not isinstance(raw_dry, bool):
                raise ValueError("dry_run must be a boolean")
            cats = _validate_categories(params)
            pressure_arg = _validate_pressure(params.get("pressure"))
            res = self._backend.prune(dry_run=raw_dry, categories=cats, pressure_override=pressure_arg)
            if not raw_dry:
                ctx.log_decision(
                    "storage-cleanup",
                    f"storage-manager freed {res.get('freedHuman', '0 B')} ({len(res.get('removed') or [])} item(s))",
                    freedBytes=int(res.get("freedBytes") or 0),
                )
            return res

        if action == "housekeeping_view":
            return self._backend.housekeeping_view()

        if action == "housekeeping_run":
            job = str(params.get("job") or "").strip()
            known = self._backend.housekeeping_jobs()
            if not job or job not in known:
                raise ValueError("unknown housekeeping job: " + (job or "(empty)"))
            raw_dry = params.get("dry", True)
            if not isinstance(raw_dry, bool):
                raise ValueError("dry must be a boolean")
            return self._backend.housekeeping_run(job, dry=raw_dry)

        raise ValueError(f"unknown storage-manager action: {action}")


def _validate_categories(params: Mapping[str, Any]) -> list[str] | None:
    # Only an omitted filter means all categories, including for destructive cleanup.
    if "categories" not in params:
        return None
    raw_cats = params["categories"]
    if not isinstance(raw_cats, list) or not all(isinstance(c, str) for c in raw_cats):
        raise ValueError("categories must be a list of category names")
    cats = [c.strip() for c in raw_cats]
    if not cats or not all(cats):
        raise ValueError("categories must contain non-empty category names")
    invalid = [c for c in cats if c not in storage.CATEGORIES]
    if invalid:
        raise ValueError("unknown storage category: " + ", ".join(invalid))
    return cats


def _validate_pressure(raw_pressure: Any) -> str | None:
    if raw_pressure is None or raw_pressure == "":
        return None
    if not isinstance(raw_pressure, str) or raw_pressure.strip().lower() not in ("ok", "warn", "critical"):
        raise ValueError("pressure must be ok, warn, or critical")
    return raw_pressure.strip().lower()
