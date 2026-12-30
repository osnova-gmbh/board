"""Reset-driven quota checks against real command-line programs and an isolated settings file."""

import itertools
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
def test_quota_probes_fresh_readings_every_five_minutes_near_reset(board, monkeypatch, tmp_path, source):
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
    clock.now += 4 * 60
    quota.tick()
    assert len(log.read_text().splitlines()) == 2  # A fresh reading is not read again sooner inside the window.
    clock.now += 60
    quota.tick()
    assert len(log.read_text().splitlines()) == 3


def usage_command(tmp_path, monkeypatch, reply="", fail=False):
    log = tmp_path / "calls"
    body = f"import pathlib, sys\nwith pathlib.Path({str(log)!r}).open('a') as f:\n    f.write('probe\\n')\n"
    body += "sys.exit(1)\n" if fail else f"print({reply!r})\n"
    monkeypatch.setenv("BOARD_AGY", command(tmp_path, "usage", body))
    monkeypatch.setattr(agents, "find_codex", lambda: "")
    return lambda: len(log.read_text().splitlines()) if log.exists() else 0


@pytest.mark.parametrize(("minutes", "left", "rank", "level"), [(45, 0.03, 2, "red"), (60, 0.03, 2, "red"),
                                                            (45, 0.15, 1, "yellow")])
def test_yellow_or_red_reading_keeps_its_level_between_calm_probes_away_from_resets(
        board, monkeypatch, tmp_path, minutes, left, rank, level):
    clock, settings, _ = board
    settings(probe_minutes=minutes)
    far = continuity._stamp(RESET + 3 * 86400)
    calls = usage_command(tmp_path, monkeypatch, json.dumps({"limits": [
        {"name": "weekly", "remaining_fraction": left, "reset_time": far}]}))
    start = clock.now
    quota.tick()
    assert calls() == 1
    while clock.now < start + (minutes + 1) * 60:
        clock.now += 30
        held = quota.view()["accounts"]["antigravity"]
        assert (quota.rank("antigravity"), held["level"]) == (rank, level), f"{clock.now - start:.0f}s after the probe"
        if clock.now - start == 20 * 60:
            assert held["windows"]["weekly"]["stale"]
            assert quota.level("antigravity") == "green"  # A stale sample cannot start a Red handover.
        quota.tick()
        assert calls() == (1 if clock.now - start < minutes * 60 else 2)  # One calm probe per probe_minutes.


@pytest.mark.parametrize(("used", "rank"), [(97, 2), (85, 1)])
def test_stale_reading_without_a_reported_reset_is_held_only_between_refreshes(board, used, rank):
    clock, _, _ = board
    put("codex", used)
    clock.now += quota.HOLD_SECS - 60
    assert quota.rank("codex") == rank
    clock.now += 120
    assert quota.rank("codex") == 0


def test_a_stale_red_reading_moves_no_thread_but_a_fresh_one_does(board):
    clock, _, _ = board
    thread = {"run": "idle", "engine": "antigravity"}
    put("antigravity", 97, RESET + 3 * 86400)
    assert quota.leave_why("t1", thread, "antigravity") == quota.RED_WHY
    clock.now += 20 * 60
    assert quota.view()["accounts"]["antigravity"]["level"] == "red"  # Held for routing and the view ...
    assert quota.leave_why("t1", thread, "antigravity") == ""          # ... but a stale sample starts no Red handover.
    put("antigravity", 97, RESET + 3 * 86400)
    assert quota.leave_why("t1", thread, "antigravity") == quota.RED_WHY


def test_a_stale_red_claude_reading_stays_red_for_routing_but_yellow_for_a_handover(board):
    clock, _, _ = board
    put("claude", 97, RESET + 3 * 86400, "seven_day")
    clock.now += 31 * 60
    assert quota.view()["accounts"]["claude"]["level"] == "red"
    assert (quota.rank("claude"), quota.spent("claude")) == (2, True)
    assert quota.level("claude") == "yellow"
    assert quota.leave_why("t1", {"run": "idle", "engine": "claude"}, "claude") == ""


def test_a_busy_account_only_probes_can_read_stays_fresh_near_yellow(board, monkeypatch, tmp_path):
    clock, _, _ = board
    left = tmp_path / "left"
    left.write_text("0.50")
    far = continuity._stamp(RESET + 3 * 86400)
    calls = usage_command(tmp_path, monkeypatch, "")
    script = tmp_path / "usage.py"
    script.write_text(script.read_text().replace("print('')", f"""import json
print(json.dumps({{'limits': [{{'name': 'weekly', 'reset_time': {far!r},
                               'remaining_fraction': float(pathlib.Path({str(left)!r}).read_text())}}]}}))"""))
    store.state["threads"]["busy"] = {"run": "running", "engine": "antigravity"}
    start = clock.now
    while clock.now < start + 10 * 60:
        quota.tick()
        clock.now += 30
    assert calls() == 1  # Half used, far from Yellow: read once per probe_minutes.
    left.write_text("0.30")
    clock.now = start + 45 * 60
    quota.tick()
    assert (calls(), quota.level("antigravity")) == (2, "green")
    left.write_text("0.03")  # The climb to Red between two calm probes.
    while quota.level("antigravity") != "red":
        assert clock.now < start + 51 * 60, "a Red climb stayed hidden from the Red handover"
        clock.now += 30
        quota.tick()


def test_a_running_red_account_stays_fresh_so_a_red_handover_can_start(board, monkeypatch, tmp_path):
    clock, _, _ = board
    far = continuity._stamp(RESET + 3 * 86400)
    calls = usage_command(tmp_path, monkeypatch, json.dumps({"limits": [
        {"name": "weekly", "remaining_fraction": 0.03, "reset_time": far}]}))
    store.state["threads"]["busy"] = {"run": "running", "engine": "antigravity"}
    start = clock.now
    quota.tick()
    while clock.now < start + 20 * 60:
        clock.now += 30
        assert quota.level("antigravity") == "red", f"no fresh Red {clock.now - start:.0f}s after the first probe"
        quota.tick()
    assert calls() >= 5  # Refreshed before each five-minute active reading turns stale.
    store.state["threads"]["busy"]["run"] = "idle"
    seen, last = calls(), quota.view()["probes"]["antigravity"]["lastProbeAt"]
    while clock.now < last + 45 * 60:
        clock.now += 30
        assert quota.rank("antigravity") == 2
        quota.tick()
        assert calls() == (seen if clock.now < last + 45 * 60 else seen + 1)  # Calm again once nothing runs.


def test_expiring_green_quota_stays_fresh_while_it_is_preferred(board, monkeypatch, tmp_path):
    clock, settings, _ = board
    settings(prefer_expiring_quota=True)
    soon = continuity._stamp(clock.now + 3 * 3600)
    calls = usage_command(tmp_path, monkeypatch, json.dumps({"limits": [
        {"name": "weekly", "remaining_fraction": 0.6, "reset_time": soon}]}))
    start = clock.now
    quota.tick()
    while clock.now < start + 46 * 60:
        clock.now += 30
        assert quota.view()["accounts"]["antigravity"]["burnSoon"], f"not preferred {clock.now - start:.0f}s after the probe"
        quota.tick()
    assert calls() == 4  # Every thirteen and a half minutes instead of once per probe_minutes.


def test_a_reset_window_opening_during_a_long_retry_wait_shortens_it(board, monkeypatch, tmp_path):
    clock, settings, _ = board
    settings(reset_schedule={"accounts": {"antigravity": WEEKLY}})
    calls = usage_command(tmp_path, monkeypatch, fail=True)
    clock.now = start = RESET - 22 * 60  # The third failure comes one minute before the window opens.
    seen, attempts = 0, []
    while len(attempts) < 4:
        quota.tick()
        if calls() > seen:
            seen = calls()
            attempts.append(clock.now - start)
        if clock.now - start == 450:  # The window opened at 420: the shown next attempt moves up with it.
            assert quota.view()["probes"]["antigravity"]["retryAt"] == start + 660
        clock.now += 30
    assert attempts == [0, 60, 360, 660]


@pytest.mark.parametrize("near", [False, True])
def test_failed_probes_wait_one_five_then_fifteen_minutes_and_at_most_the_reset_interval_near_one(
        board, monkeypatch, tmp_path, near):
    clock, settings, _ = board
    if near:
        settings(reset_schedule={"accounts": {"antigravity": WEEKLY}})
    calls = usage_command(tmp_path, monkeypatch, fail=True)
    clock.now = RESET - 10 * 60 if near else RESET + 3 * 3600
    seen, attempts = 0, []
    while len(attempts) < 5:
        quota.tick()
        if calls() > seen:
            seen = calls()
            attempts.append(clock.now)
        clock.now += 30
    gaps = [b - a for a, b in itertools.pairwise(attempts)]
    assert gaps == ([60, 300, 300, 300] if near else [60, 300, 900, 900])
    assert quota.view()["probes"]["antigravity"]["consecutiveFailures"] == 5


@pytest.mark.parametrize("near", [True, False])
def test_idle_claude_checks_wait_the_reset_interval_near_a_reset_and_probe_minutes_elsewhere(
        board, monkeypatch, tmp_path, near):
    clock, settings, _ = board
    log = tmp_path / "claude-calls"
    answer = "print('{\"type\":\"result\", \"subtype\":\"success\", \"result\":\"OK\"}')" if near else "sys.exit(1)"
    exe = command(tmp_path, "claude", f"import pathlib, sys\nwith pathlib.Path({str(log)!r}).open('a') as f:\n"
                                      f"    f.write('probe\\n')\n{answer}\n")
    monkeypatch.setattr(config, "CLAUDE", exe)
    monkeypatch.setattr(agents, "find_codex", lambda: "")
    monkeypatch.setenv("BOARD_AGY", str(tmp_path / "missing"))
    if near:
        settings(reset_schedule={"accounts": {"claude": WEEKLY}})
        clock.now = RESET - 3600
        put("claude", 93, RESET + 3 * 86400, "seven_day", status="allowed_warning")  # Stale by the time it starts.
        clock.now = RESET - 10 * 60
    else:
        put("claude", 93, RESET - 3 * 3600, status="allowed_warning")
        clock.now = RESET + 3600
    pace = 5 * 60 if near else 45 * 60
    start, seen, attempts = clock.now, 0, []
    while clock.now <= start + pace + 60:
        quota.tick()
        calls = len(log.read_text().splitlines()) if log.exists() else 0
        if calls > seen:
            seen = calls
            attempts.append(clock.now - start)
        clock.now += 30
    assert attempts == [0, pace]  # A paid check never runs every minute, after success or failure.


def claude_command(tmp_path, monkeypatch):
    log = tmp_path / "claude-calls"
    monkeypatch.setattr(config, "CLAUDE", command(tmp_path, "claude", f"""import pathlib
with pathlib.Path({str(log)!r}).open('a') as f:
    f.write('probe\\n')
print('{{"type":"result", "subtype":"success", "result":"OK"}}')
"""))
    monkeypatch.setattr(agents, "find_codex", lambda: "")
    monkeypatch.setenv("BOARD_AGY", str(tmp_path / "missing"))
    return lambda: len(log.read_text().splitlines()) if log.exists() else 0


@pytest.mark.parametrize(("reading", "checks"), [("unread", 0), ("green", 0), ("stale yellow", 22)])
def test_a_scheduled_reset_brings_idle_claude_checks_only_for_a_stale_yellow_or_red_reading(
        board, monkeypatch, tmp_path, reading, checks):
    clock, settings, _ = board
    settings(reset_schedule={"accounts": {"claude": WEEKLY}})
    calls = claude_command(tmp_path, monkeypatch)
    clock.now = RESET - 20 * 60 - (3600 if reading == "stale yellow" else 0)
    if reading != "unread":
        put("claude", 93 if reading == "stale yellow" else 10, RESET + 3 * 86400, "seven_day")
    clock.now = RESET - 20 * 60
    while clock.now <= RESET + 100 * 60:
        quota.tick()
        clock.now += 30
    assert calls() == checks  # Every reset_probe_minutes from 15 minutes before to 90 after, or never: each is paid.


def test_a_reported_reset_alone_brings_no_idle_claude_check_before_it_passes(board, monkeypatch, tmp_path):
    clock, _, _ = board
    calls = claude_command(tmp_path, monkeypatch)
    clock.now = RESET - 3600
    put("claude", 93, RESET, "seven_day", status="allowed_warning")
    clock.now = RESET - 20 * 60
    while clock.now < RESET:
        quota.tick()
        clock.now += 30
    assert calls() == 0
    quota.tick()
    assert calls() == 1  # The passed Yellow window is checked once its reset is due.
    assert "seven_day" not in store.state["quota"]["claude"]


@pytest.mark.parametrize(("prefer", "short_in", "weekly_in", "checks"), [
    (True, 2, 5, [0, 2700]), (True, 0.1, 5, [0, 2700]), (False, 2, 5, []), (True, 2, 96, [])])
def test_idle_claude_with_spare_quota_is_refreshed_once_per_probe_interval_when_expiring_quota_is_preferred(
        board, monkeypatch, tmp_path, prefer, short_in, weekly_in, checks):
    clock, settings, _ = board
    settings(prefer_expiring_quota=prefer)
    calls = claude_command(tmp_path, monkeypatch)
    start = clock.now
    clock.now = start - 31 * 60
    put("claude", 20, start + short_in * 3600, "five_hour")   # (0.1: a reset six minutes away, still calm)
    put("claude", 40, start + weekly_in * 3600, "seven_day")
    clock.now, seen, attempts = start, 0, []
    while clock.now <= start + 50 * 60:
        quota.tick()
        if calls() > seen:
            seen = calls()
            attempts.append(clock.now - start)
        clock.now += 30
    assert attempts == checks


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
    put("codex", 40, RESET + 4 * 3600, "other")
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


def test_burn_soon_needs_room_in_every_window_and_all_of_them_resetting_soon(board):
    clock, _, _ = board
    now = clock.now
    put("claude", 40, now + 3600, "five_hour")
    put("claude", 30, now + 4 * 86400, "seven_day")
    account = quota.view()["accounts"]["claude"]
    assert (account["resetSource"], round(account["hoursToReset"], 2)) == ("live", 1)
    assert (account["unusedPct"], round(account["fullResetHours"]), account["burnSoon"]) == (60, 96, False)
    assert "claude green" not in quota.note()  # Only the five-hour window resets soon; the weekly allowance stays.
    put("claude", 30, now + 3 * 3600, "seven_day")
    account = quota.view()["accounts"]["claude"]
    assert (round(account["fullResetHours"], 2), account["fullResetSource"], account["burnSoon"]) == (3, "live", True)
    assert round(account["hoursToReset"], 2) == 1
    assert "claude green with 60% unused (reported reset in 3.0h)" in quota.note()
    put("claude", 78, now + 3600, "five_hour")
    account = quota.view()["accounts"]["claude"]
    assert (account["level"], account["unusedPct"], account["burnSoon"]) == ("green", 22, False)
    put("claude", 40, now + 3600, "five_hour")
    put("claude", 78, now + 3 * 3600, "seven_day")
    account = quota.view()["accounts"]["claude"]
    assert (account["unusedPct"], account["burnSoon"]) == (22, False)  # The later-resetting window has the least room.
    put("claude", 30, now + 3 * 3600, "seven_day")
    put("claude", 40, now + 3600, "five_hour")
    put("claude", 10, 0, "extra")
    account = quota.view()["accounts"]["claude"]
    assert (account["fullResetHours"], account["fullResetSource"], account["burnSoon"]) == (None, "none", False)


def test_burn_soon_ignores_stale_windows_and_waits_for_every_calendar_entry(board):
    clock, settings, _ = board
    now = clock.now
    clock.now = now - 1900
    put("claude", 30, now + 3 * 3600, "seven_day")
    clock.now = now
    put("claude", 10, now + 2 * 3600, "five_hour")
    account = quota.view()["accounts"]["claude"]
    assert account["windows"]["seven_day"]["stale"]
    assert (account["level"], account["unusedPct"], round(account["fullResetHours"])) == ("green", None, 3)
    assert not account["burnSoon"]  # A stale weekly reading is not proof of spare weekly allowance.
    put("claude", 30, now + 3 * 3600, "seven_day")
    account = quota.view()["accounts"]["claude"]
    assert (account["unusedPct"], account["burnSoon"]) == (70, True)
    settings(reset_schedule={"accounts": {"antigravity": [*WEEKLY, {"interval_hours": 5, "anchor": "2026-01-01T00:00:00Z"}]}})
    clock.now = RESET + 2 * 3600
    put("antigravity", 30)
    account = quota.view()["accounts"]["antigravity"]
    assert (account["resetSource"], round(account["hoursToReset"])) == ("schedule", 4)
    assert (account["fullResetSource"], round(account["fullResetHours"]), account["burnSoon"]) == ("schedule", 166, False)
    store.state["quota"].clear()
    settings(reset_schedule={"accounts": {"antigravity": WEEKLY}})
    clock.now = RESET - 600
    put("antigravity", 30, 0, "a")
    put("antigravity", 40, RESET + 3 * 3600, "b")
    account = quota.view()["accounts"]["antigravity"]
    assert (account["fullResetSource"], round(account["fullResetHours"], 1), account["burnSoon"]) == ("live", 3.2, True)
    assert "antigravity green with 60% unused (reported reset in 3.2h)" in quota.note()


def test_a_five_hour_reading_alone_neither_burns_nor_lifts_the_reserve_before_a_weekly_calendar_reset(board):
    clock, settings, _ = board
    settings(reset_schedule={"accounts": {"claude": WEEKLY}}, prefer_expiring_quota=True,
             supervisor_reserve_pct=70, supervisor_engine="claude")
    clock.now = RESET + 3600
    put("claude", 40, clock.now + 2 * 3600, "five_hour")
    account = quota.view()["accounts"]["claude"]
    assert (account["fullResetSource"], round(account["fullResetHours"]), account["burnSoon"]) == ("schedule", 167, False)
    assert "claude green" not in quota.note()
    assert quota._burn_time("claude", clock.now, continuity.settings()) == float("inf")
    put("claude", 72, clock.now + 3 * 3600, "five_hour")
    assert quota.reserved("claude")  # The weekly allowance stays: work stays off the supervisor.
    put("claude", 72, clock.now + 3 * 3600, "seven_day")
    account = quota.view()["accounts"]["claude"]
    assert (account["fullResetSource"], round(account["fullResetHours"]), account["burnSoon"]) == ("live", 3, True)
    assert not quota.reserved("claude")  # A reported weekly reset stands in for the calendar's.


def test_expiring_quota_routing_orders_by_the_last_window_reset_not_the_short_window(board, monkeypatch, tmp_path):
    clock, settings, _ = board
    settings(prefer_expiring_quota=True)
    exe = command(tmp_path, "available-engine", "")
    monkeypatch.setattr(agents, "find_codex", lambda: exe)
    monkeypatch.setenv("BOARD_AGY", exe)
    now = clock.now
    put("codex", 10, now + 3600, "300m")
    put("codex", 20, now + 5 * 3600, "10080m")
    put("antigravity", 50, now + 2 * 3600)
    assert quota.route("claude") == "antigravity"
    put("antigravity", 50, now + 4 * 86400)
    assert quota.route("claude") == "codex"
    put("codex", 20, now + 4 * 86400, "10080m")
    assert quota.route("claude") == "claude"


def test_a_hand_edited_calendar_keeps_its_usable_windows_and_says_what_it_left_out(board):
    clock, settings, _ = board
    settings(reset_schedule={"accounts": {"claude": WEEKLY, "codex": [{"weekday": "sat", "time": "20:00"}, {"weekday": "Thu", "time": "8:00"}],
                                          "agy": WEEKLY, "antigravity": [{"interval_hours": 1, "anchor": "2026-01-01T00:00:00Z"}]}})
    clock.now = RESET - 600
    quota_view = quota.view()
    assert set(quota_view["accounts"]) == {"claude", "codex"}  # No account for a name the board doesn't know.
    assert quota_view["accounts"]["claude"]["resetSource"] == "schedule"
    assert quota_view["accounts"]["codex"]["hoursToReset"] == pytest.approx(12 + 1 / 6)
    problem = quota_view["resetScheduleProblem"]
    assert "not agy" in problem and "For codex" in problem and "For antigravity" in problem
    assert f"reset_schedule is ignored ({problem})" in quota.note()
    settings(reset_schedule={"accounts": {"claude": WEEKLY}})
    assert quota.view()["resetScheduleProblem"] == ""


def test_reset_settings_are_validated_and_persisted(board):
    _, _, path = board
    calendar = {"timezone": "UTC", "accounts": {"claude": [*WEEKLY, {"interval_hours": 5}]}}
    assert runsettings.save("continuity.reset_schedule", calendar) == ""
    assert runsettings.save("continuity.reset_probe_minutes", 2) == ""
    assert runsettings.save("continuity.prefer_expiring_quota", True) == ""
    before = path.read_text()
    assert runsettings.save("continuity.reset_schedule", {"timezone": "../invalid"})
    assert runsettings.save("continuity.reset_schedule", {"accounts": {"agy": WEEKLY}})
    assert runsettings.save("continuity.reset_schedule", {"accounts": {"claude": [{"interval_hours": 1.75}]}})
    assert runsettings.save("continuity.reset_probe_minutes", 31)
    assert runsettings.save("continuity.burn_before_reset_hours", -1)
    assert path.read_text() == before
    assert json.loads(before)["continuity"]["reset_schedule"] == calendar
