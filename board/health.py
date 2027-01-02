"""Read-only hardware telemetry and admission protection for new local work.

Sensors run on a background sampler, never from admission while store.lock is held.
Missing sensors are reported as unavailable; they are never invented or treated as zero.
"""
from __future__ import annotations

import copy
from collections.abc import Callable
import csv
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from . import config, hostmem

# Least time between two samples. Plugins tick once per scheduler round of Board's process (about ten seconds,
# orch.events_loop), so every round samples; a shorter gap here only keeps round jitter from skipping one.
SAMPLE_SECONDS = 5.0
# A reading this old no longer describes the machine: new local work waits for a fresh one.
STALE_SECONDS = 60.0
# PowerShell's start and the CIM processor-load query take seconds on a busy machine, which is when the reading matters.
WINDOWS_TIMEOUT = 15.0
MB = 1024 * 1024
DEFAULTS = {
    "gpu_temp_warn": 80.0, "gpu_temp_pause": 88.0,
    "cpu_temp_warn": 85.0, "cpu_temp_pause": 95.0,
    "min_ram_free_mb": 1024.0, "max_load_per_cpu": 2.0,
}

# Temperature is Kelvin in the formatted performance class, decikelvin in ACPI.
# Windows has no Unix load average: report CPU demand (busy cores + queue) instead.
WINDOWS_QUERY = r"""
$ErrorActionPreference = 'SilentlyContinue'
$thermal = @(Get-CimInstance Win32_PerfFormattedData_Counters_ThermalZoneInformation |
    Where-Object { $_.Temperature -gt 273 -and $_.Temperature -le 423 } |
    Select-Object Name,Temperature)
$acpi = @()
if (!$thermal.Count) {
    $acpi = @(Get-CimInstance -Namespace root/wmi MSAcpi_ThermalZoneTemperature |
        Select-Object CurrentTemperature)
}
@{
    thermal = $thermal; acpi = $acpi
    memory = Get-CimInstance Win32_OperatingSystem | Select-Object FreePhysicalMemory,TotalVisibleMemorySize
    pagefiles = @(Get-CimInstance Win32_PageFileUsage | Select-Object AllocatedBaseSize,CurrentUsage)
    processors = @(Get-CimInstance Win32_Processor | Select-Object LoadPercentage)
    system = Get-CimInstance Win32_PerfFormattedData_PerfOS_System | Select-Object ProcessorQueueLength
} | ConvertTo-Json -Depth 4 -Compress
"""


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _temperature(value: Any) -> float | None:
    number = _number(value)
    return round(number, 2) if number is not None and 0 < number <= 150 else None


def _command(args: list[str], timeout: float = 3) -> str:
    """Fixed commands only, bounded even when a driver or CIM provider hangs."""
    try:
        result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8-sig", errors="replace",
                                timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


NVIDIA_FIELDS = "index,uuid,temperature.gpu,utilization.gpu,power.draw,memory.used,memory.total,memory.free"


def parse_nvidia(text: str) -> list[dict[str, Any]]:
    gpus = []
    for row in csv.reader(text.splitlines()):
        if len(row) != 8:
            continue
        index, uuid, temp, util, power, used, total, free = [part.strip() for part in row]
        gpu_id = _number(index)
        if gpu_id is None or not gpu_id.is_integer():
            continue
        # The UUID names the card even when the driver renumbers the rest after one card drops out.
        known = uuid if uuid and not uuid.startswith("[") and uuid.upper() != "N/A" else None
        gpus.append({"index": int(gpu_id), "uuid": known, "temp_c": _temperature(temp), "utilization_pct": _number(util),
                     "power_w": _number(power), "vram_used_mb": _number(used), "vram_total_mb": _number(total),
                     "vram_free_mb": _number(free)})
    return gpus


def parse_sensors(text: str) -> list[float]:
    """Only CPU chips: a hot SSD or chipset is not a CPU temperature."""
    try:
        chips = json.loads(text)
    except (ValueError, TypeError):
        return []
    temperatures: list[float] = []
    if not isinstance(chips, dict):
        return temperatures
    for name, chip in chips.items():
        if not any(cpu in name.lower() for cpu in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal")):
            continue
        if not isinstance(chip, dict):
            continue
        for feature in chip.values():
            if isinstance(feature, dict):
                for key, value in feature.items():
                    temp = _temperature(value)
                    if key.startswith("temp") and key.endswith("_input") and temp is not None:
                        temperatures.append(temp)
    return temperatures


def _linux(result: dict[str, Any], thermal_root: Path, meminfo: Path) -> None:
    temperatures = []
    for zone in thermal_root.glob("thermal_zone*"):
        try:
            kind = (zone / "type").read_text().strip().lower()
            if any(cpu in kind for cpu in ("cpu", "x86_pkg", "acpitz", "soc", "processor")):
                temp = _temperature(float((zone / "temp").read_text()) / 1000)
                if temp is not None:
                    temperatures.append(temp)
        except (OSError, ValueError):
            continue
    if shutil.which("sensors"):
        temperatures.extend(parse_sensors(_command(["sensors", "-j"])))
    result["cpu_temp_c"] = max(temperatures, default=None)
    try:
        text = meminfo.read_text(encoding="ascii", errors="replace")
        ram = hostmem.parse_meminfo(text)
        if ram:
            result.update(ram_total_mb=ram[0] / MB, ram_free_mb=ram[1] / MB)
        swap = {}
        for line in text.splitlines():
            name, _, value = line.partition(":")
            if name in ("SwapTotal", "SwapFree"):
                parts = value.split()
                number = _number(parts[0]) if parts else None
                if number is not None and parts[1:] == ["kB"]:
                    swap[name] = number / 1024
        result.update(swap_total_mb=swap.get("SwapTotal"), swap_free_mb=swap.get("SwapFree"))
    except OSError:
        pass
    loadavg = getattr(os, "getloadavg", None)      # Unix only
    try:
        if loadavg is not None:
            result["load_average"] = list(loadavg())
            result["load_per_cpu"] = result["load_average"][0] / result["cpu_count"]
            result["load_source"] = "load_average_1m"
    except OSError:
        pass


def _objects(value: Any) -> list[dict[str, Any]]:
    return [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, dict)]


def parse_windows(text: str, cpu_count: int) -> dict[str, Any]:
    try:
        raw = json.loads(text.lstrip("\ufeff"))
    except (ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    temperatures = []
    for key, field, scale in (("thermal", "Temperature", 1), ("acpi", "CurrentTemperature", 10)):
        for zone in _objects(raw.get(key)):
            kelvin = _number(zone.get(field))
            temp = _temperature(kelvin / scale - 273.15) if kelvin is not None else None
            if temp is not None:
                temperatures.append(temp)
    result: dict[str, Any] = {"cpu_temp_c": max(temperatures, default=None)}
    memory = raw.get("memory")
    if isinstance(memory, dict):
        for source, target in (("FreePhysicalMemory", "ram_free_mb"), ("TotalVisibleMemorySize", "ram_total_mb")):
            number = _number(memory.get(source))
            result[target] = number / 1024 if number is not None else None
    pages = raw.get("pagefiles")
    if isinstance(pages, list):
        total, used = 0.0, 0.0
        for page in _objects(pages):
            size, current = _number(page.get("AllocatedBaseSize")), _number(page.get("CurrentUsage"))
            if size is None or current is None:
                break
            total += size
            used += current
        else:
            result.update(swap_total_mb=total, swap_free_mb=max(0.0, total - used))
    loads = [_number(cpu.get("LoadPercentage")) for cpu in _objects(raw.get("processors"))]
    valid = [value for value in loads if value is not None and value <= 100]
    system = raw.get("system")
    queue = _number(system.get("ProcessorQueueLength")) if isinstance(system, dict) else None
    if valid and queue is not None:
        result["load_per_cpu"] = sum(valid) / len(valid) / 100 + queue / max(1, cpu_count)
        result["load_source"] = "windows_cpu_demand"
    return result


def sample(*, platform: str | None = None, thermal_root: Path = Path("/sys/class/thermal"),
           meminfo: Path = Path("/proc/meminfo"), disk_path: Path | None = None) -> dict[str, Any]:
    platform = sys.platform if platform is None else platform
    result: dict[str, Any] = dict(sampled_at=time.time(), cpu_count=os.cpu_count() or 1, cpu_temp_c=None, gpus=[],
                                  ram_total_mb=None, ram_free_mb=None, swap_total_mb=None, swap_free_mb=None,
                                  disk_total_mb=None, disk_free_mb=None, load_average=None, load_per_cpu=None,
                                  load_source=None)
    if platform.startswith("linux"):
        _linux(result, thermal_root, meminfo)
    elif platform == "win32":
        query = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_QUERY]
        result.update(parse_windows(_command(query, timeout=WINDOWS_TIMEOUT), result["cpu_count"]))
    if shutil.which("nvidia-smi"):
        result["gpus"] = parse_nvidia(_command(["nvidia-smi", "--query-gpu=" + NVIDIA_FIELDS,
                                                "--format=csv,noheader,nounits"]))
    try:
        disk = shutil.disk_usage(disk_path or config.DATA)
        result.update(disk_total_mb=disk.total / MB, disk_free_mb=disk.free / MB)
    except OSError:
        pass
    result["unavailable"] = [key for key in ("cpu_temp_c", "ram_free_mb", "swap_free_mb", "disk_free_mb", "load_per_cpu")
                             if result[key] is None]
    if not result["gpus"]:
        result["unavailable"].append("gpus")
    return result


def thresholds(raw: Any) -> dict[str, float]:
    raw = raw if isinstance(raw, dict) else {}
    values = {key: DEFAULTS[key] if _number(raw.get(key)) is None else float(raw[key]) for key in DEFAULTS}
    for kind in ("cpu", "gpu"):
        warn, pause = f"{kind}_temp_warn", f"{kind}_temp_pause"
        if values[warn] and values[pause] and values[warn] > values[pause]:
            values[warn] = values[pause]
    return values


def _sensors(reading: dict[str, Any]) -> list[tuple[str, str, str, Any]]:
    """(key, label, kind, temperature) per temperature sensor. A GPU's key is its UUID, else its index, so a pause
    follows the card that ran hot, whatever the other cards read."""
    found = [("cpu", "CPU", "cpu", reading.get("cpu_temp_c"))]
    gpus = reading.get("gpus")
    for position, gpu in enumerate(gpus if isinstance(gpus, list) else []):
        if not isinstance(gpu, dict):
            continue
        index, uuid = gpu.get("index"), gpu.get("uuid")
        number = index if isinstance(index, int) and not isinstance(index, bool) else None
        name = uuid if isinstance(uuid, str) and uuid else str(number) if number is not None else f"#{position}"
        found.append(("gpu:" + name, f"GPU {number if number is not None else position}", "gpu", gpu.get("temp_c")))
    return found


def assess(reading: dict[str, Any], settings: Any = None, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Cooldown state of one reading. previous: the last assessment; a sensor it paused stays paused until that same
    sensor reads below its warning temperature (below pause when warning is off), or its pause threshold is set to 0."""
    limits = thresholds(settings)
    last: dict[str, Any] = previous if isinstance(previous, dict) else {}
    latched = {key for key in last.get("paused_sensors") or [] if isinstance(key, str)}
    raw_labels = last.get("sensor_labels")
    labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
    sensors = _sensors(reading)
    present = {key for key, *_ in sensors}
    # A card that paused and then vanished from nvidia-smi (driver reset, fell off the bus) still counts as hot.
    sensors += [(key, str(labels.get(key) or "GPU"), "gpu", None) for key in sorted(latched - present)
                if key.startswith("gpu:")]
    reasons: list[str] = []
    warnings: list[str] = []
    paused_sensors: list[str] = []
    sensor_labels: dict[str, str] = {}
    for key, label, kind, raw in sensors:
        warn, pause = limits[f"{kind}_temp_warn"], limits[f"{kind}_temp_pause"]
        value = _number(raw)
        was_paused = key in latched and bool(pause)
        if value is None:
            if was_paused:
                reasons.append(f"{label} temperature unavailable after critical reading")
                paused_sensors.append(key)
                sensor_labels[key] = label
            continue
        reason = f"{label} temperature {value:g} C"
        if pause and (value >= pause or (was_paused and value >= (warn or pause))):
            reasons.append(reason)
            paused_sensors.append(key)
            sensor_labels[key] = label
        elif warn and value >= warn:
            warnings.append(reason)
    free, load = _number(reading.get("ram_free_mb")), _number(reading.get("load_per_cpu"))
    if free is not None and limits["min_ram_free_mb"] and free < limits["min_ram_free_mb"]:
        reasons.append(f"free RAM {free:.0f} MB")
    if load is not None and limits["max_load_per_cpu"] and load > limits["max_load_per_cpu"]:
        reasons.append(f"load per CPU {load:.2f}")
    return {"state": "pause" if reasons else "warn" if warnings else "ok", "reasons": reasons + warnings,
            "thresholds": limits, "paused_sensors": paused_sensors, "sensor_labels": sensor_labels}


class Monitor:
    def __init__(self, sampler: Callable[[], dict[str, Any]] | None = None) -> None:
        self._lock = threading.Lock()
        self._sampling = threading.Lock()
        self._reading: dict[str, Any] = {}
        self._previous: dict[str, Any] = {}
        self._sampled_mono = -math.inf
        self._error = ""
        self._sampler = sampler

    def refresh(self) -> bool:
        """Take one sample. False when another refresh is under way or the sampler failed: the last reading stays,
        ages, and turns stale."""
        if not self._sampling.acquire(blocking=False):
            return False
        try:
            try:
                reading = self._sampler() if self._sampler is not None else sample()
            except Exception as exc:        # a broken sensor source must not take the protection down with it
                with self._lock:
                    self._error = f"{type(exc).__name__}: {exc}"
                return False
            with self._lock:
                self._reading, self._error = reading, ""
                self._sampled_mono = time.monotonic()
            return True
        finally:
            self._sampling.release()

    def view(self, settings: Any = None) -> dict[str, Any]:
        with self._lock:
            reading = copy.deepcopy(self._reading)
            guard = assess(reading, settings, self._previous)
            self._previous = guard
            age = time.monotonic() - self._sampled_mono
            reading["guard"] = guard
            reading["age_s"] = round(age, 1) if math.isfinite(age) else None
            reading["stale"] = age > STALE_SECONDS
            reading["sample_error"] = self._error
        return reading

