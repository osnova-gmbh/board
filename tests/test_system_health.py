"""Sensor formats at the OS boundary; real admission, disk, outbox and child processes."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

TMP = Path(tempfile.mkdtemp(prefix="board-system-health-"))
os.environ["BOARD_DATA"] = str(TMP)
for _name in [name for name in sys.modules if name == "board" or name.startswith("board.")]:
    del sys.modules[_name]

from board import config, health, plugins, runs, store, super_agent
from board.plugins_builtin.system_health import SystemHealthPlugin


@pytest.fixture(autouse=True)
def isolated_monitor(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    # Board's own free-memory floor is not under test: this host's free memory must not hold a launch
    settings.write_text(json.dumps({"local_free_mb_min": 0}))
    monkeypatch.setattr(config, "SETTINGS_FILE", settings)
    registry = plugins.PluginRegistry(data_root=tmp_path)
    registry.register(SystemHealthPlugin())
    monkeypatch.setattr(plugins, "REGISTRY", registry)
    monkeypatch.setattr(plugins, "_builtins_loaded", True)
    store.state = store.load()
    store.state.update(threads={}, messages=[])
    store.procs.clear()
    runs._reserved.clear()
    runs._starting.clear()
    yield
    registry.stop_all()
    store.procs.clear()
    runs._reserved.clear()
    runs._starting.clear()


def reading(monkeypatch, **values):
    sample = dict(sampled_at=time.time(), cpu_count=4, cpu_temp_c=45, gpus=[], ram_free_mb=8192, load_per_cpu=0.1)
    sample.update(values)
    monkeypatch.setattr(health, "sample", lambda **_: dict(sample))
    if not plugins.REGISTRY.describe_one("system-health")["running"]:
        plugins.REGISTRY.start_enabled()
    else:
        plugins.REGISTRY.get("system-health").monitor.refresh()
    return sample


def queued(tid, **extra):
    thread = dict(id=tid, title=tid, status="working", run="idle", cwd=str(TMP), engine="claude")
    thread.update(extra)
    msg = dict(id="message-" + tid, thread=tid, text="test work", state="queued", at=store.now())
    store.state["threads"][tid] = thread
    store.state["messages"].append(msg)
    return thread, msg


def test_linux_thermal_memory_swap_and_disk(tmp_path, monkeypatch):
    for name, kind, value in (("0", "x86_pkg_temp", "62000"), ("1", "cpu-thermal", "71000"),
                              ("2", "nvme", "99000"), ("3", "acpitz", "bad")):
        zone = tmp_path / ("thermal_zone" + name)
        zone.mkdir()
        (zone / "type").write_text(kind)
        (zone / "temp").write_text(value)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 8388608 kB\nMemFree: 1 kB\nMemAvailable: 2097152 kB\nSwapTotal: 4194304 kB\nSwapFree: 3145728 kB\n")
    monkeypatch.setattr(health.shutil, "which", lambda _: None)
    monkeypatch.setattr(health.os, "getloadavg", lambda: (8.0, 4.0, 2.0), raising=False)   # absent on Windows
    monkeypatch.setattr(health.os, "cpu_count", lambda: 4)
    result = health.sample(platform="linux", thermal_root=tmp_path, meminfo=meminfo, disk_path=tmp_path)
    assert result["cpu_temp_c"] == 71
    assert (result["ram_total_mb"], result["ram_free_mb"]) == (8192, 2048)
    assert (result["swap_total_mb"], result["swap_free_mb"]) == (4096, 3072)
    assert result["load_average"] == [8, 4, 2] and result["load_per_cpu"] == 2
    assert 0 < result["disk_free_mb"] <= result["disk_total_mb"]


def test_sensor_commands_and_optional_gpu_fields(tmp_path, monkeypatch):
    commands = []

    def command(args, timeout=3):
        commands.append(args)
        if args[0] == "sensors":
            return json.dumps({"coretemp-isa-0000": {"Core 0": {"temp2_input": 81.5}},
                               "k10temp-pci-00c3": {"Tctl": {"temp1_input": 83}},
                               "nvme-pci-0100": {"Composite": {"temp1_input": 101}}})
        return ("0, GPU-1f2e3d4c-aaaa-bbbb-cccc-000000000001, 78, 91, 135.5, 4000, 8000, 4000\n"
                "1, [N/A], N/A, [Not Supported], N/A, 0, 24000, 24000\n0, 78, 91, 135.5, 4000, 8000, 4000\nbad\n")

    monkeypatch.setattr(health, "_command", command)
    monkeypatch.setattr(health.shutil, "which", lambda name: name)
    result = health.sample(platform="linux", thermal_root=tmp_path, meminfo=tmp_path / "missing", disk_path=tmp_path)
    assert result["cpu_temp_c"] == 83
    assert result["gpus"][0] == dict(index=0, uuid="GPU-1f2e3d4c-aaaa-bbbb-cccc-000000000001", temp_c=78,
                                    utilization_pct=91, power_w=135.5, vram_used_mb=4000, vram_total_mb=8000,
                                    vram_free_mb=4000)
    assert result["gpus"][1]["uuid"] is None and result["gpus"][1]["temp_c"] is None
    assert result["gpus"][1]["vram_total_mb"] == 24000 and len(result["gpus"]) == 2
    assert commands[0] == ["sensors", "-j"]
    assert commands[1] == ["nvidia-smi", "--query-gpu=" + health.NVIDIA_FIELDS, "--format=csv,noheader,nounits"]
    assert result["ram_free_mb"] is None and result["swap_free_mb"] is None


@pytest.mark.parametrize("thermal,acpi,expected", [
    ([{"Name": "\\_TZ.THRM", "Temperature": 315}], [], 41.85),
    ([], [{"CurrentTemperature": 3182}], 45.05),
    ([{"Temperature": 0}, {"Temperature": 4294967295}], [], None),
])
def test_windows_sensor_units_and_pressure(thermal, acpi, expected, tmp_path, monkeypatch):
    payload = dict(thermal=thermal, acpi=acpi, memory=dict(FreePhysicalMemory=2097152, TotalVisibleMemorySize=8388608),
                   pagefiles=[dict(AllocatedBaseSize=4096, CurrentUsage=1000)],
                   processors=[dict(LoadPercentage=50)], system=dict(ProcessorQueueLength=4))
    calls = []

    def command(args, timeout=3):
        calls.append(args)
        # PowerShell and the CIM processor query need more than the default on a busy PC
        assert timeout == health.WINDOWS_TIMEOUT
        return json.dumps(payload)

    monkeypatch.setattr(health, "_command", command)
    monkeypatch.setattr(health.shutil, "which", lambda _: None)
    monkeypatch.setattr(health.os, "cpu_count", lambda: 4)
    result = health.sample(platform="win32", disk_path=tmp_path)
    assert result["cpu_temp_c"] == expected
    assert result["ram_free_mb"] == 2048 and result["swap_free_mb"] == 3096
    assert result["load_average"] is None
    assert result["load_per_cpu"] == 1.5 and result["load_source"] == "windows_cpu_demand"
    assert calls[0][:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    assert "Win32_PerfFormattedData_Counters_ThermalZoneInformation" in calls[0][4]


@pytest.mark.parametrize("text", ["", "not json", "[]", '{"processors":[{"LoadPercentage":"NaN"}]}'])
def test_missing_or_malformed_sensors_stay_unknown(text):
    result = health.parse_windows(text, 4)
    assert result.get("cpu_temp_c") is None and result.get("load_per_cpu") is None
    assert health.parse_sensors(text) == []
    assert health.parse_nvidia(text) == []


@pytest.mark.parametrize("values", [dict(cpu_temp_c=96), dict(gpus=[dict(temp_c=89)]),
                                     dict(ram_free_mb=512), dict(load_per_cpu=2.1)])
def test_critical_pressure_holds_first_local_launch_but_cloud_continues(monkeypatch, values):
    reading(monkeypatch, **values)
    thread, msg = queued("local")
    assert runs.waits_for_slot("local", msg)
    assert msg["state"] == "queued" and "hardware cooldown" in thread["slotWait"]["text"]
    _, remote = queued("remote", cloud=True)
    assert not runs.waits_for_slot("remote", remote)
    assert runs.free_slots() == []


def test_warning_serializes_concurrent_local_reservations_and_cooling_releases_queue(monkeypatch):
    reading(monkeypatch, cpu_temp_c=87)
    for i in range(12):
        queued(str(i))
    # Reserve as start_run does; every caller races through the real store lock.
    def admit(tid):
        runs._starting[tid] = 1
        msg = next(m for m in store.state["messages"] if m["thread"] == tid)
        return not runs.waits_for_slot(tid, msg)

    with ThreadPoolExecutor(max_workers=12) as pool:
        admitted = list(pool.map(admit, map(str, range(12))))
    assert sum(admitted) == 1
    assert len(runs._reserved) == 1
    reading(monkeypatch, cpu_temp_c=40)
    held = next(tid for tid, thread in store.state["threads"].items() if thread.get("slotWait"))
    msg = next(m for m in store.state["messages"] if m["thread"] == held)
    assert not runs.waits_for_slot(held, msg)
    assert "slotWait" not in store.state["threads"][held]


def test_hysteresis_defaults_and_disable():
    hot = health.assess(dict(cpu_temp_c=96))
    assert hot["state"] == "pause" and hot["paused_sensors"] == ["cpu"]
    assert health.assess(dict(cpu_temp_c=90), previous=hot)["state"] == "pause"
    assert health.assess(dict(cpu_temp_c=84), previous=hot)["state"] == "ok"
    assert health.assess({}, previous=health.assess({}))["state"] == "ok"
    # Pause threshold only (warning off): the latch holds down to the pause temperature itself
    no_warning = dict(cpu_temp_warn=0)
    assert health.assess(dict(cpu_temp_c=94), no_warning, health.assess(dict(cpu_temp_c=96), no_warning))["state"] == "ok"
    invalid = {name: "NaN" for name in health.DEFAULTS}
    assert health.thresholds(invalid) == health.DEFAULTS
    disabled = dict.fromkeys(health.DEFAULTS, 0)
    assert health.assess(dict(cpu_temp_c=99, ram_free_mb=1, load_per_cpu=100), disabled)["state"] == "ok"


def test_missing_critical_sensor_does_not_release_cooldown_and_latches_are_independent():
    hot = health.assess(dict(cpu_temp_c=99))
    unavailable = health.assess(dict(cpu_temp_c=None), previous=hot)
    assert unavailable["state"] == "pause" and unavailable["paused_sensors"] == ["cpu"]
    assert health.assess(dict(cpu_temp_c=70), previous=unavailable)["state"] == "ok"
    low_ram = health.assess(dict(cpu_temp_c=40, ram_free_mb=1))
    # A previous RAM pause must not latch an unrelated, merely warm CPU at critical severity.
    assert health.assess(dict(cpu_temp_c=87, ram_free_mb=8192), previous=low_ram)["state"] == "warn"


def test_losing_the_hot_gpu_reading_keeps_the_pause_while_another_card_is_cool():
    hot = health.assess(dict(gpus=[dict(index=0, temp_c=99), dict(index=1, temp_c=40)]))
    assert hot["state"] == "pause" and hot["paused_sensors"] == ["gpu:0"]
    unreadable = health.assess(dict(gpus=[dict(index=0, temp_c=None), dict(index=1, temp_c=40)]), previous=hot)
    assert unreadable["state"] == "pause"
    assert unreadable["reasons"] == ["GPU 0 temperature unavailable after critical reading"]
    cool = health.assess(dict(gpus=[dict(index=0, temp_c=70), dict(index=1, temp_c=40)]), previous=unreadable)
    assert cool["state"] == "ok" and cool["paused_sensors"] == []
    # Switching the GPU pause off releases it explicitly; the CPU latch is untouched by GPU settings
    assert health.assess(dict(gpus=[dict(index=1, temp_c=40)]), dict(gpu_temp_pause=0), unreadable)["state"] == "ok"


def nvidia_rows(*cards):
    return "".join(f"{index}, {uuid}, {temp}, 50, 120, 1000, 8000, 7000\n" for index, uuid, temp in cards)


def test_gpu_pause_follows_the_card_through_nvidia_output_and_local_admission(tmp_path, monkeypatch):
    # Real parsing, assessment, plugin and admission; only the nvidia-smi process is replaced by its output
    outputs = iter([
        nvidia_rows((0, "GPU-hot", 99), (1, "GPU-cool", 40)),
        nvidia_rows((0, "GPU-hot", "[N/A]"), (1, "GPU-cool", 40)),  # the hot card stops reporting a temperature
        nvidia_rows((0, "GPU-cool", 40)),                            # it drops out and the driver renumbers the other
        "",                                                           # nvidia-smi fails outright
        nvidia_rows((0, "GPU-hot", 83), (1, "GPU-cool", 40)),         # back, still above its warning temperature
        nvidia_rows((0, "GPU-hot", 70), (1, "GPU-cool", 40)),         # cooled down
    ])
    monkeypatch.setattr(health, "_command", lambda args, timeout=3: next(outputs) if args[0] == "nvidia-smi" else "")
    monkeypatch.setattr(health.shutil, "which", lambda name: name if name == "nvidia-smi" else None)
    # Only temperatures decide here: this machine's real load must not add a reason of its own
    config.SETTINGS_FILE.write_text(json.dumps({"health_guard": {"max_load_per_cpu": 0}}))

    class Backend:
        def sample(self, disk_path):
            return health.sample(platform="linux", thermal_root=tmp_path, meminfo=tmp_path / "none", disk_path=disk_path)

    plugins.REGISTRY.register(SystemHealthPlugin(Backend()), replace=True)
    assert plugins.REGISTRY.start_enabled() == ["system-health"]
    seen = [plugins.local_dispatch_reason(0)]
    for _ in range(5):
        plugins.REGISTRY.tick_due(force=True, admission=True)
        seen.append(plugins.local_dispatch_reason(0))
    assert seen == ["hardware cooldown: GPU 0 temperature 99 C"] + \
        ["hardware cooldown: GPU 0 temperature unavailable after critical reading"] * 3 + \
        ["hardware cooldown: GPU 0 temperature 83 C", ""]


def test_unwritable_plugin_data_keeps_cooldown_active_and_reports_the_error(tmp_path, monkeypatch):
    blocker = tmp_path / "plugins" / "system-health"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("a file where the plugin's data folder belongs")
    reading(monkeypatch, cpu_temp_c=99)
    described = plugins.REGISTRY.describe_one("system-health")
    assert described["running"] and not described["lastError"]
    assert plugins.local_dispatch_reason(0) == "hardware cooldown: CPU temperature 99 C"
    thread, msg = queued("local")
    assert runs.waits_for_slot("local", msg) and "hardware cooldown" in thread["slotWait"]["text"]
    assert described["status"]["persist_error"]
    assert any(line.startswith("Saving plugin data failed: ") for line in described["card"]["details"])
    ticked = plugins.REGISTRY.tick_due(force=True, admission=True)
    assert ticked["ticked"] == ["system-health"] and ticked["errors"] == {}
    assert plugins.local_dispatch_reason(0) == "hardware cooldown: CPU temperature 99 C"
    blocker.unlink()
    plugins.REGISTRY.tick_due(force=True, admission=True)
    assert plugins.REGISTRY.describe_one("system-health")["status"]["persist_error"] == ""
    assert json.loads((blocker / "data.json").read_text())["sample"]["cpu_temp_c"] == 99


def test_sampler_failure_keeps_protection_running_and_holds_launches_until_a_reading(monkeypatch):
    def broken(**_):
        raise RuntimeError("sensor driver crashed")

    monkeypatch.setattr(health, "sample", broken)
    assert plugins.REGISTRY.start_enabled() == ["system-health"]
    assert plugins.local_dispatch_reason(0) == "hardware check: no hardware sample yet (RuntimeError: sensor driver crashed)"
    card = plugins.REGISTRY.describe_one("system-health")["card"]
    assert card["status"] == "critical"
    assert card["headline"].startswith("New local work paused: no hardware sample yet")
    reading(monkeypatch, cpu_temp_c=40)
    assert plugins.local_dispatch_reason(0) == ""
    assert plugins.REGISTRY.describe_one("system-health")["card"]["headline"] == "Hardware ready for local work"


def test_stale_reading_holds_launches_and_card_and_supervisor_say_so(monkeypatch):
    reading(monkeypatch, cpu_temp_c=40)
    assert plugins.local_dispatch_reason(0) == ""
    monkeypatch.setattr(health, "STALE_SECONDS", 0.0)
    time.sleep(0.05)
    assert plugins.local_dispatch_reason(0).startswith("hardware check: no fresh hardware sample for ")
    thread, msg = queued("local")
    assert runs.waits_for_slot("local", msg) and "no fresh hardware sample" in thread["slotWait"]["text"]
    card = plugins.REGISTRY.describe_one("system-health")["card"]
    assert card["status"] == "critical" and card["headline"].startswith("New local work paused: no fresh hardware sample")
    _, digest = super_agent._compose_digest("shadow", super_agent.aggregate_state(), [], 0)
    assert "System Health: New local work paused: no fresh hardware sample for" in digest


def test_fleet_lane_starts_and_ticks_only_plugins_that_guard_local_work(monkeypatch):
    ticks = []

    class Optional(plugins.BasePlugin):
        manifest = plugins.PluginManifest(id="optional-helper", name="Optional", version="1.0.0", description="",
                                          default_enabled=True, tick_interval_s=1.0)

        def tick(self, ctx, now):
            ticks.append(now)
            return {"ok": True}

    plugins.REGISTRY.register(Optional())
    monkeypatch.setattr(health, "sample", lambda **_: dict(sampled_at=time.time(), cpu_count=4, cpu_temp_c=99, gpus=[]))
    assert plugins.REGISTRY.start_enabled(admission=True) == ["system-health"]
    assert not plugins.REGISTRY.describe_one("optional-helper")["running"]
    assert plugins.local_dispatch_reason(0) == "hardware cooldown: CPU temperature 99 C"
    assert plugins.REGISTRY.tick_due(force=True, admission=True)["ticked"] == ["system-health"]
    assert ticks == [] and not plugins.REGISTRY.describe_one("optional-helper")["running"]
    assert plugins.REGISTRY.tick_due(force=True, admission=False)["ticked"] == ["optional-helper"]
    assert plugins.REGISTRY.describe_one("system-health")["tickCount"] == 1


def test_admission_never_invokes_sensor_io_under_store_lock(monkeypatch):
    reading(monkeypatch, cpu_temp_c=99)

    def forbidden():
        raise AssertionError("sampling on admission")

    monkeypatch.setattr(health, "sample", forbidden)
    _, msg = queued("local")
    with store.lock:
        assert runs.waits_for_slot("local", msg)


def test_supervisor_includes_plugin_hardware_pressure(monkeypatch):
    reading(monkeypatch, cpu_temp_c=99)
    summary = super_agent.aggregate_state()
    assert summary["plugins"]["plugins"][0]["status"]["cpu_temp_c"] == 99
    _, digest = super_agent._compose_digest("shadow", summary, [], 0)
    assert "New local work paused" in digest


def test_cooldown_survives_queue_sweeps_and_cooling_launches_a_real_run(monkeypatch):
    config.SETTINGS_FILE.write_text(json.dumps({"agents": "fixture-agent", "local_free_mb_min": 0, "fixture_agent": {
        "enabled": True, "decider_mode": "stub", "decision": "complete"}}))
    monkeypatch.setenv("BOARD_FIXTURE_AGENT", "1")
    reading(monkeypatch, cpu_temp_c=99)
    thread, msg = queued("local", engine="fixture-agent", driver="board")
    runs.start_run("local", msg)
    for _ in range(12):
        assert runs.sweep_queue() == []
        assert msg["state"] == "queued" and not msg.get("sweepTries")
        assert "local" not in store.procs
    reading(monkeypatch, cpu_temp_c=40)
    try:
        assert runs.sweep_queue() == ["local"]
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and (msg["state"] == "queued" or "local" in store.procs):
            time.sleep(0.05)
        assert msg["state"] == "answered", msg
        assert thread.get("runId") and "slotWait" not in thread
        assert msg.get("answer"), msg
        assert any(json.loads(line).get("ev") == "start" for line in (config.DATA / "usage.jsonl").read_text().splitlines())
    finally:
        for process in list(store.procs.values()):
            runs.kill_tree(process)
        store.procs.clear()


def test_plugin_registration_is_deferred_and_toggle_stops_cooldown(monkeypatch):
    assert plugins.REGISTRY.describe_one("system-health")["running"] is False
    assert plugins.local_dispatch_reason(0) == ""
    reading(monkeypatch, cpu_temp_c=99)
    assert plugins.local_dispatch_reason(0)
    ctx = plugins.PluginContext("system-health", data_root=plugins.REGISTRY._data_root)
    assert ctx.load_data()["sample"]["cpu_temp_c"] == 99
    result = plugins.REGISTRY.set_enabled("system-health", False)
    assert not result["running"] and plugins.local_dispatch_reason(0) == ""
    stopped = plugins.REGISTRY.describe_one("system-health")
    assert not stopped["status"]["running"] and stopped["status"]["admission"] == {"state": "off", "reason": ""}
    assert stopped["card"]["status"] == "disabled" and stopped["card"]["headline"] == "Off"
    assert json.loads(config.SETTINGS_FILE.read_text())["plugins"]["system-health"]["enabled"] is False


def test_real_sensor_sample_is_json_and_reads_filesystem(tmp_path):
    report = health.sample(disk_path=tmp_path)
    assert report["disk_free_mb"] > 0
    assert report["cpu_count"] >= 1
    assert json.loads(json.dumps(report, allow_nan=False))["sampled_at"] == report["sampled_at"]


def test_command_timeout_is_unavailable():
    assert health._command([sys.executable, "-I", "-c", "import time; time.sleep(10)"]) == ""
    assert health._command([sys.executable, "-I", "-c", "raise SystemExit(1)"]) == ""
