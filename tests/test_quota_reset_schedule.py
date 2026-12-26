"""Reset-driven quota checks against real command-line programs and an isolated settings file."""

import json
import os
import pathlib
import runpy
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from types import SimpleNamespace

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="quota-resets-"))
os.environ["BOARD_DATA"] = str(TMP)
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity, quota, runsettings, store

assert config.DATA == TMP
FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "continuity" / "stand_in.py"
RESET = datetime.fromisoformat("2026-12-26T08:00:00Z").timestamp()
WEEKLY = [{"weekday": "sat", "time": "08:00"}]


@pytest.fixture
def board(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.setattr(store, "state", {**store.state, "threads": {}, "messages": [], "quota": {}, "accounts": {}})
    monkeypatch.setattr(quota, "_health", {})
    clock = SimpleNamespace(now=RESET - 600)
    monkeypatch.setattr(quota, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(store, "now", lambda: continuity._stamp(clock.now))

    def settings(**overrides):
        path.write_text(json.dumps({"continuity": {"enabled": True, "order": {"work": ["claude", "codex", "antigravity"]},
                                                   **overrides}}), encoding="utf-8")

    settings()
    return clock, settings, path


def command(tmp_path, name, body):
    script = tmp_path / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    return runpy.run_path(str(FIXTURE))["make_python_cli"](tmp_path / "bin", script, name=name)


def put(engine, used, reset=0, window="weekly", status=""):
    quota.record(engine, [{"window": window, "used": used, "resets": reset, "status": status}], "stream")


@pytest.mark.parametrize("source", ["live", "schedule"])
def test_quota_probes_fresh_readings_every_five_minutes_near_reset_and_waits_forty_five_away(board, monkeypatch, tmp_path, source):
    clock, settings, _ = board
    if source == "schedule":
        settings(reset_schedule={"accounts": {"antigravity": WEEKLY}})
    log = tmp_path / "calls"
    reported = {"name": "weekly", "remaining_fraction": 0.6}
    if source == "live":
        reported["reset_time"] = continuity._stamp(RESET)
    exe = command(tmp_path, "usage", f"""import json, pathlib, sys
assert sys.argv[1:] == ['usage', '--json']
with pathlib.Path({str(log)!r}).open('a') as f:
    f.write('probe\\n')
print(json.dumps({{'limits': [{reported!r}]}}))
""")
    monkeypatch.setenv("BOARD_AGY", exe)
    monkeypatch.setattr(agents, "find_codex", lambda: "")
    clock.now = RESET - 20 * 60
    quota.tick()
    assert log.read_text().splitlines() == ["probe"]
    clock.now += 4 * 60
    quota.tick()
    assert len(log.read_text().splitlines()) == 1
    clock.now += 60
    quota.tick()
    assert len(log.read_text().splitlines()) == 2  # Five minutes after last attempt despite fresh readings.
    clock.now = RESET + 90 * 60
    quota.tick()
    assert len(log.read_text().splitlines()) == 3
    clock.now += 44 * 60
    quota.tick()
    assert len(log.read_text().splitlines()) == 3
    clock.now += 60
    quota.tick()
    assert len(log.read_text().splitlines()) == 4


@pytest.mark.parametrize("source", ["live", "schedule"])
def test_idle_claude_reads_green_after_reset_and_keeps_unrelated_readings(board, monkeypatch, tmp_path, source):
    clock, settings, _ = board
    clock.now = RESET - 3600
    put("claude", 93, RESET if source == "live" else RESET + 300, status="allowed_warning")
    put("claude", 32, RESET + 2 * 3600, "short")
    if source == "schedule":
        settings(reset_schedule={"accounts": {"claude": WEEKLY}})
    clock.now = RESET - 60
    assert quota.level("claude") == "yellow"
    new_reset = RESET + 7 * 86400
    exe = command(tmp_path, "claude", f"""import json, pathlib, sys
args = sys.argv[1:]
assert args[args.index('--tools') + 1] == ''
assert args[args.index('--max-turns') + 1] == '1'
assert args[args.index('--output-format') + 1] == 'stream-json'
assert '--no-session-persistence' in args and '--strict-mcp-config' in args
assert not list(pathlib.Path.cwd().iterdir()) and sys.stdin.read().strip() == 'Reply with the single word OK.'
print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{'status': 'allowed', 'utilization': 0.18,
                  'rateLimitType': 'weekly', 'resetsAt': {new_reset}}}}}))
print(json.dumps({{'type': 'result', 'subtype': 'success', 'result': 'OK'}}))
""")
    monkeypatch.setattr(config, "CLAUDE", exe)
    monkeypatch.setattr(agents, "find_codex", lambda: "")
    monkeypatch.setenv("BOARD_AGY", str(tmp_path / "missing"))
    clock.now = RESET + 60
    quota.tick()
    account = quota.view()["accounts"]["claude"]
    assert account["level"] == "green"
    assert account["windows"]["weekly"]["used"] == 18
    assert account["windows"]["weekly"]["source"] == "probe"
    assert account["windows"]["short"]["used"] == 32


def test_claude_probe_is_skipped_when_disabled_running_or_hard_out(board, monkeypatch, tmp_path):
    clock, settings, _ = board
    marker = tmp_path / "called"
    exe = command(tmp_path, "claude", f"import pathlib\npathlib.Path({str(marker)!r}).touch()\n")
    monkeypatch.setattr(config, "CLAUDE", exe)
    monkeypatch.setattr(agents, "find_codex", lambda: "")
    monkeypatch.setenv("BOARD_AGY", str(tmp_path / "missing"))
    calendar = {"accounts": {"claude": WEEKLY}}
    settings(reset_schedule=calendar, probe_claude=False)
    quota.tick()
    assert not marker.exists()
    settings(reset_schedule=calendar)
    store.state["threads"]["current"] = {"run": "running", "cloudProvider": "claude"}
    quota.tick()
    assert not marker.exists()
    store.state["threads"].clear()
    store.state["accounts"]["claude"] = {"until": continuity._stamp(clock.now + 1800)}
    quota.tick()
    assert not marker.exists()


def test_claude_check_expires_only_old_windows_and_yields_to_live_telemetry(board, monkeypatch, tmp_path):
    clock, _, _ = board
    put("claude", 97, RESET, "weekly")
    put("claude", 99, RESET, "short")
    clock.now = RESET + 60
    started, resume = tmp_path / "started", tmp_path / "resume"
    command_line = command(tmp_path, "claude", f"""import pathlib, time
pathlib.Path({str(started)!r}).touch()
for _ in range(500):
    if pathlib.Path({str(resume)!r}).exists():
        break
    time.sleep(0.01)
print('{{"type":"result", "subtype":"success", "result":"OK"}}')
""")
    monkeypatch.setattr(config, "CLAUDE", command_line)
    monkeypatch.setattr(agents, "find_codex", lambda: "")
    monkeypatch.setenv("BOARD_AGY", str(tmp_path / "missing"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        probe = pool.submit(quota.tick)
        deadline = time.monotonic() + 3
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started.exists()
        assert store.lock.acquire(timeout=1), "quota probe held the store lock during the subprocess"
        try:
            put("claude", 40, RESET + 3600, "short")
        finally:
            store.lock.release()
            resume.touch()
        probe.result(timeout=5)
    assert set(store.state["quota"]["claude"]) == {"short"}
    account = quota.view()["accounts"]["claude"]
    assert account["level"] == "green"
    assert account["windows"]["short"]["used"] == 40


def test_burn_hints_distinguish_measured_usage_from_estimated_reset_and_route_only_on_opt_in(board, monkeypatch, tmp_path):
    clock, settings, _ = board
    calendar = {"accounts": {"antigravity": WEEKLY}}
    settings(reset_schedule=calendar)
    put("codex", 50, RESET + 3600)
    put("codex", 78, RESET + 86400, "other")
    put("claude", 10, RESET + 86400)
    account = quota.view()["accounts"]["antigravity"]
    assert (account["resetSource"], account["unusedPct"], account["burnSoon"]) == ("schedule", None, False)
    put("antigravity", 75)
    exe = command(tmp_path, "available-engine", "")
    monkeypatch.setattr(agents, "find_codex", lambda: exe)
    monkeypatch.setenv("BOARD_AGY", exe)
    accounts = quota.view()["accounts"]
    assert accounts["codex"]["resetSource"] == "live"
    assert accounts["codex"]["unusedPct"] == 50
    assert accounts["antigravity"]["unusedPct"] == 25
    assert accounts["antigravity"]["burnSoon"]
    assert "antigravity green with 25% unused (scheduled reset" in quota.note()
    assert quota.route("claude") == "claude"
    settings(reset_schedule=calendar, prefer_expiring_quota=True)
    assert quota.route("claude") == "antigravity"
    store.state["accounts"]["antigravity"] = {"until": continuity._stamp(clock.now + 300)}
    assert quota.route("claude") == "codex"
    put("codex", 76, RESET + 3600)
    assert not quota.view()["accounts"]["codex"]["burnSoon"]
    assert quota.route("claude") == "claude"


def test_reset_settings_are_validated_and_persisted(board):
    _, _, path = board
    calendar = {"timezone": "UTC", "accounts": {"claude": [*WEEKLY, {"interval_hours": 5}]}}
    assert runsettings.save("continuity.reset_schedule", calendar) == ""
    assert runsettings.save("continuity.reset_probe_minutes", 2) == ""
    assert runsettings.save("continuity.prefer_expiring_quota", True) == ""
    before = path.read_text()
    assert runsettings.save("continuity.reset_schedule", {"timezone": "../invalid"})
    assert runsettings.save("continuity.reset_probe_minutes", 31)
    assert runsettings.save("continuity.burn_before_reset_hours", -1)
    assert path.read_text() == before
    assert json.loads(before)["continuity"]["reset_schedule"] == calendar
