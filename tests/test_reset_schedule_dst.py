"""Reset calendar edge cases: DST gaps and overlaps, reported-versus-calendar precedence, the burnSoon boundary."""

import json
from itertools import pairwise
import os
import pathlib
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="reset-dst-"))
os.environ["BOARD_DATA"] = str(TMP)
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import comeback, config, continuity, quota, reset_schedule as schedule, store
from board.db import SqliteBoardStore

HERE = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = HERE / "scripts" / "quota_report.py"
HOUR = 3600


def at(stamp):
    return datetime.fromisoformat(stamp).timestamp()


def calendar(*windows, timezone="UTC", account="claude"):
    return {"reset_schedule": {"timezone": timezone, "accounts": {account: list(windows)}}}


def weekly(zone, weekday, clock):
    return calendar({"weekday": weekday, "time": clock}, timezone=zone)


def next_reset(settings, now, live=None):
    return schedule.next_expected_reset("claude", now, settings=settings, live=live)


def resets_between(settings, first, last, step=1800):
    """Every distinct next reset seen while `now` walks from first to last, with the walk's stamps and hours."""
    seen, now = [], first
    while now <= last:
        got = next_reset(settings, now)
        assert got.stamp and got.hours is not None and got.hours > 0, (now, got)
        stamp = at(got.stamp.replace("Z", "+00:00"))
        assert stamp > now and abs((stamp - now) / HOUR - got.hours) < 1e-9
        if not seen or seen[-1] != stamp:
            seen.append(stamp)
        now += step
    return seen


# ---- 1. spring-forward gaps and fall-back overlaps -------------------------------------------------------------------

@pytest.mark.parametrize(("zone", "weekday", "now", "expected"), [
    # Paris 2026-03-29: 02:00 -> 03:00. 02:30 does not exist: it moves forward by the gap, to 03:30 CEST.
    ("Europe/Paris", "sun", "2026-03-29T00:00:00Z", "2026-03-29T01:30:00Z"),
    ("Europe/Paris", "sun", "2026-03-29T01:30:00Z", "2026-04-05T00:30:00Z"),
    # New York 2026-03-08: 02:00 -> 03:00, same rule: 02:30 is 03:30 EDT = 07:30Z.
    ("America/New_York", "sun", "2026-03-08T00:00:00Z", "2026-03-08T07:30:00Z"),
    ("America/New_York", "sun", "2026-03-08T07:30:00Z", "2026-03-15T06:30:00Z"),
    # Paris 2026-10-25: 03:00 -> 02:00, 02:30 happens twice; the first (CEST, 00:30Z) counts.
    ("Europe/Paris", "sun", "2026-10-24T22:00:00Z", "2026-10-25T00:30:00Z"),
    ("Europe/Paris", "sun", "2026-10-25T00:30:00Z", "2026-11-01T01:30:00Z"),
    ("Europe/Paris", "sun", "2026-10-25T01:15:00Z", "2026-11-01T01:30:00Z"),   # (the repeated 02:30 CET is no reset)
    # New York 2026-11-01: 02:00 -> 01:00; 01:30 happens twice, the first (EDT, 05:30Z) counts.
    ("America/New_York", "sun", "2026-10-31T12:00:00Z", "2026-11-01T05:30:00Z"),
])
def test_weekly_reset_on_a_missing_or_repeated_wall_time_is_one_instant(zone, weekday, now, expected):
    clock = "01:30" if expected.startswith("2026-11-01T05") else "02:30"
    assert next_reset(weekly(zone, weekday, clock), at(now)).stamp == expected


@pytest.mark.parametrize(("zone", "first", "last", "weekday", "clock"), [
    (zone, first, last, weekday, clock)
    for zone, first, last in (("Europe/Paris", "2026-03-18T00:00:00Z", "2026-04-12T00:00:00Z"),
                              ("Europe/Paris", "2026-10-15T00:00:00Z", "2026-11-10T00:00:00Z"),
                              ("America/New_York", "2026-03-01T00:00:00Z", "2026-03-24T00:00:00Z"),
                              ("America/New_York", "2026-10-25T00:00:00Z", "2026-11-14T00:00:00Z"),
                              ("Australia/Lord_Howe", "2026-03-30T00:00:00Z", "2026-04-20T00:00:00Z"))   # 30-minute shift
    for weekday in ("sat", "sun") for clock in ("00:30", "01:30", "02:30", "03:30")])
def test_weekly_resets_around_dst_never_skip_repeat_or_drift(zone, first, last, weekday, clock):
    settings = weekly(zone, weekday, clock)
    seen = resets_between(settings, at(first), at(last))
    tz = ZoneInfo(zone)
    assert seen == sorted(set(seen))
    for before, after in pairwise(seen):
        assert 166 <= (after - before) / HOUR <= 170, (before, after)   # one week, give or take the DST shift
    for stamp in seen:
        local = datetime.fromtimestamp(stamp, tz)
        assert local.strftime("%a").lower() == weekday
        hour, minute = (int(x) for x in clock.split(":"))
        wanted = hour * 60 + minute
        got = local.hour * 60 + local.minute
        assert got == wanted or got - wanted in (60, 30), (local, clock)   # a missing time moves forward by the gap


@pytest.mark.parametrize(("zone", "weekday", "clock", "reset"), [
    ("Europe/Paris", "sun", "02:30", "2026-03-29T01:30:00Z"),
    ("Europe/Paris", "sun", "02:30", "2026-10-25T00:30:00Z"),
    ("Europe/Paris", "sun", "02:00", "2026-03-29T01:00:00Z"),
    ("America/New_York", "sun", "02:30", "2026-03-08T07:30:00Z"),
    ("America/New_York", "sun", "01:30", "2026-11-01T05:30:00Z"),
    ("America/New_York", "sun", "03:00", "2026-03-08T07:00:00Z"),
])
def test_probe_window_around_a_dst_reset_is_continuous_and_exact(zone, weekday, clock, reset):
    """[-15m, +90m] around the reset: every 5-minute probe tick is inside, one second either side is outside, and the
    reset stays ahead (never negative) until its own instant."""
    settings = weekly(zone, weekday, clock)
    stamp = at(reset)
    assert next_reset(settings, stamp - 1).stamp == reset.replace("+00:00", "Z")
    for delta in range(-15 * 60, 90 * 60 + 1, 300):
        assert schedule.in_reset_window("claude", stamp + delta, settings=settings), delta
    assert not schedule.in_reset_window("claude", stamp - 15 * 60 - 1, settings=settings)
    assert not schedule.in_reset_window("claude", stamp + 90 * 60 + 1, settings=settings)
    after = next_reset(settings, stamp)          # at the instant itself the reset has happened: the next is a week on
    assert 166 <= after.hours <= 170 and after.source == "schedule"


def test_five_minute_ticks_through_a_dst_night_are_inside_the_window_from_minus_15_to_plus_90_minutes():
    settings = weekly("Europe/Paris", "sun", "02:30")
    reset = at("2026-03-29T01:30:00Z")
    inside = [schedule.in_reset_window("claude", reset + 300 * i, settings=settings) for i in range(-5, 24)]
    assert inside == [False, False] + [True] * 22 + [False] * 5      # -25m, -20m out; -15m ... +90m in; +95m ... out


def test_entries_around_a_gap_each_resolve_to_one_instant_in_order():
    settings = calendar({"weekday": "sun", "time": "01:59"}, {"weekday": "sun", "time": "02:30"},
                        {"weekday": "sun", "time": "03:00"}, timezone="Europe/Paris")
    now = at("2026-03-29T00:00:00Z")
    got = sorted(s for s in schedule._scheduled("claude", now, settings, {}) if now <= s <= now + 3 * HOUR)
    assert got == [at("2026-03-29T00:59:00Z"), at("2026-03-29T01:00:00Z"), at("2026-03-29T01:30:00Z")]


@pytest.mark.parametrize("zone", ["Europe/Paris", "America/New_York"])
def test_rolling_window_ignores_dst_it_counts_elapsed_hours(zone):
    """A rolling interval is elapsed time: an anchor kept in local wall time keeps its UTC period across a DST change."""
    anchor = "2026-03-28T20:00:00+00:00"
    settings = calendar({"interval_hours": 24, "anchor": anchor}, timezone=zone)
    for now, expected in (("2026-03-29T00:30:00Z", "2026-03-29T20:00:00Z"), ("2026-03-29T20:00:00Z", "2026-03-30T20:00:00Z"),
                          ("2026-10-25T19:59:59Z", "2026-10-25T20:00:00Z")):
        assert next_reset(settings, at(now)).stamp == expected
    weekly_hours = calendar({"interval_hours": 168, "anchor": "2026-03-22T12:00:00Z"}, timezone=zone)
    assert next_reset(weekly_hours, at("2026-03-29T12:00:00Z")).stamp == "2026-04-05T12:00:00Z"


def test_rolling_probe_windows_a_period_apart_never_overlap_into_negative_intervals():
    settings = calendar({"interval_hours": 2, "anchor": "2026-03-29T00:00:00Z"}, timezone="Europe/Paris")
    start = at("2026-03-28T22:00:00Z")
    previous = None
    for i in range(12 * 12):
        now = start + 300 * i
        got = next_reset(settings, now)
        assert got.hours is not None and 0 < got.hours <= 2
        if previous:
            assert at(got.stamp.replace("Z", "+00:00")) >= previous
        previous = at(got.stamp.replace("Z", "+00:00"))


# ---- 2. a reported reset against a calendar entry --------------------------------------------------------------------

def test_a_reported_reset_of_the_entrys_own_length_replaces_the_calendar_estimate_even_when_later():
    settings = weekly("Europe/Paris", "sun", "02:30")
    now = at("2026-03-28T12:00:00Z")
    live = {"seven_day": at("2026-03-29T03:00:00Z")}          # the provider says 03:00Z, the calendar says 01:30Z
    assert next_reset(settings, now, live) == ("2026-03-29T03:00:00Z", 15, "live")
    assert next_reset(settings, now).stamp == "2026-03-29T01:30:00Z"


def test_a_reported_reset_of_another_length_never_replaces_the_calendar_entry():
    settings = weekly("America/New_York", "sun", "02:30")
    now = at("2026-03-07T12:00:00Z")
    live = {"five_hour": at("2026-03-07T15:00:00Z")}
    assert next_reset(settings, now, live) == ("2026-03-07T15:00:00Z", 3, "live")
    later = at("2026-03-08T06:00:00Z")
    live = {"five_hour": at("2026-03-08T09:00:00Z")}
    assert next_reset(settings, later, live) == ("2026-03-08T07:30:00Z", 1.5, "schedule")
    assert schedule.last_scheduled("claude", later, settings=settings, live=live) == at("2026-03-08T07:30:00Z")


def test_a_reported_weekly_reset_that_already_passed_falls_back_to_the_calendar():
    settings = weekly("Europe/Paris", "sun", "02:30")
    now = at("2026-03-29T01:00:00Z")
    live = {"seven_day": at("2026-03-28T23:00:00Z")}
    assert next_reset(settings, now, live) == ("2026-03-29T01:30:00Z", 0.5, "schedule")


def test_a_tie_between_reported_and_calendar_resets_is_reported_live():
    settings = weekly("Europe/Paris", "sun", "02:30")
    now = at("2026-03-29T00:00:00Z")
    live = {"unified": at("2026-03-29T01:30:00Z")}            # a window whose length no name states
    assert next_reset(settings, now, live) == ("2026-03-29T01:30:00Z", 1.5, "live")


def test_two_calendar_lengths_each_take_their_own_reported_window():
    settings = calendar({"interval_hours": 5}, {"weekday": "sun", "time": "02:30"}, timezone="Europe/Paris")
    now = at("2026-03-28T22:00:00Z")
    live = {"five_hour": at("2026-03-29T01:00:00Z"), "seven_day": at("2026-03-29T03:00:00Z")}
    assert next_reset(settings, now, live) == ("2026-03-29T01:00:00Z", 3, "live")
    # the reported five-hour reset anchors the rolling entry; the reported weekly one replaces the weekly estimate
    assert schedule.last_scheduled("claude", now, settings=settings, live=live) == at("2026-03-29T03:00:00Z")
    only_five = {"five_hour": live["five_hour"]}     # no weekly report: the calendar's 02:30 (01:30Z) stands
    assert schedule.last_scheduled("claude", now, settings=settings, live=only_five) == at("2026-03-29T01:30:00Z")
    after_five = at("2026-03-29T01:10:00Z")          # the five-hour reset passed: it anchors the next one, five hours on
    assert next_reset(settings, after_five, live) == ("2026-03-29T03:00:00Z", pytest.approx(11 / 6), "live")
    assert schedule.last_scheduled("claude", after_five, settings=settings, live=live) == at("2026-03-29T06:00:00Z")
    assert next_reset(settings, after_five, only_five) == ("2026-03-29T01:30:00Z", pytest.approx(1 / 3), "schedule")


def test_the_rolling_anchor_is_the_latest_reported_window_of_its_length_and_an_explicit_anchor_wins():
    now = at("2026-03-29T12:30:00Z")
    rolling = calendar({"interval_hours": 5})
    live = {"five_hour": at("2026-03-29T10:00:00Z"), "300m": at("2026-03-29T11:00:00Z")}
    assert next_reset(rolling, now, live).stamp == "2026-03-29T16:00:00Z"        # the later report anchors: 11:00 + 5h
    anchored = calendar({"interval_hours": 5, "anchor": "2026-03-29T06:00:00Z"})
    assert schedule.last_scheduled("claude", now, settings=anchored, live={"five_hour": at("2026-03-29T10:00:00Z")}) \
        == at("2026-03-29T16:00:00Z")


def test_in_reset_window_counts_reported_and_calendar_resets_separately_for_the_same_length():
    settings = weekly("Europe/Paris", "sun", "02:30")
    calendar_reset, live_reset = at("2026-03-29T01:30:00Z"), at("2026-03-29T05:30:00Z")
    live = {"seven_day": live_reset}
    for reset in (calendar_reset, live_reset):
        assert schedule.in_reset_window("claude", reset, settings=settings, live=live)
    assert schedule.in_reset_window("claude", live_reset, settings=settings, live=live, include_live=False) is False
    assert schedule.in_reset_window("claude", calendar_reset, settings=settings, live=live, include_live=False)


# ---- the engine probe's cadence --------------------------------------------------------------------------------------

@pytest.fixture
def board(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.setattr(store, "state", {**store.state, "threads": {}, "messages": [], "quota": {}, "accounts": {}})
    monkeypatch.setattr(quota, "_health", {})
    clock = SimpleNamespace(now=at("2026-03-29T00:00:00Z"))
    monkeypatch.setattr(quota, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(store, "now", lambda: continuity._stamp(clock.now))

    def settings(**overrides):
        path.write_text(json.dumps({"continuity": {"enabled": True, "order": {"work": ["claude", "codex", "antigravity"]},
                                                   **overrides}}), encoding="utf-8")

    settings()
    return clock, settings, path


def test_comeback_probes_at_the_reset_interval_inside_a_dst_reset_window_and_at_the_slow_one_outside(board):
    _, settings, _ = board
    settings(reset_schedule={"timezone": "Europe/Paris", "accounts": {"claude": [{"weekday": "sun", "time": "02:30"}]}},
             probe_minutes=45, reset_probe_minutes=5)
    comeback._booted.add("claude")
    reset = at("2026-03-29T01:30:00Z")                           # 02:30 does not exist in Paris: 03:30 CEST
    mark = {"until": continuity._stamp(reset + 10 * HOUR), "at": continuity._stamp(reset - 3 * HOUR), "kind": "limit"}

    def due(last, now):
        return comeback.due("claude", dict(mark, probedAt=continuity._stamp(last)), now)

    for edge in (-15 * 60, 0, 90 * 60):                          # the window's edges and middle: every five minutes
        now = reset + edge
        assert not due(now - 299, now) and due(now - 300, now)
    now = reset - 15 * 60 - 1                                    # one second outside: the slow interval
    assert not due(now - 600, now) and not due(now - 45 * 60 + 1, now) and due(now - 45 * 60, now)
    now = reset + 90 * 60 + 1
    assert not due(now - 600, now) and due(now - 45 * 60, now)
    wrong = at("2026-03-29T00:30:00Z")                           # where 02:30 CEST would have put it, an hour early
    assert not due(wrong - 600, wrong)




# ---- 3. burnSoon at the horizon --------------------------------------------------------------------------------------

def put(engine, used, reset=0, window="weekly"):
    quota.record(engine, [{"window": window, "used": used, "resets": reset, "status": ""}], "stream")


def burn(account="claude"):
    facts = quota.view()["accounts"][account]
    return facts["burnSoon"], facts["fullResetHours"], facts["fullResetSource"]


@pytest.mark.parametrize(("offset", "expected"), [(-1, True), (0, True), (1, False)])
def test_burn_soon_flips_exactly_after_the_burn_before_reset_horizon(board, offset, expected):
    clock, settings, _ = board
    horizon = schedule.BURN_BEFORE_RESET_HOURS * HOUR
    put("claude", 40, clock.now + horizon + offset, "five_hour")
    put("claude", 40, clock.now + horizon + offset, "seven_day")
    assert burn()[0] is expected
    settings(burn_before_reset_hours=2)
    assert burn()[0] is False
    put("claude", 40, clock.now + 2 * HOUR + offset, "five_hour")
    put("claude", 40, clock.now + 2 * HOUR + offset, "seven_day")
    assert burn()[0] is expected


def test_burn_soon_needs_every_window_inside_the_horizon_and_a_reset_still_ahead(board):
    clock, _, _ = board
    horizon = schedule.BURN_BEFORE_RESET_HOURS * HOUR
    put("claude", 40, clock.now + 600, "five_hour")
    put("claude", 40, clock.now + horizon + 1, "seven_day")                     # one second past the horizon
    assert burn()[0] is False
    put("claude", 40, clock.now + horizon, "seven_day")
    assert burn()[0] is True
    put("claude", 40, clock.now + 1, "seven_day")                               # about to reset: still ahead
    assert burn() == (True, pytest.approx(600 / 3600), "live")                  # (the five-hour window resets last)
    clock.now += 2          # the weekly window is resetting right now: its next period is unknown, so nothing burns
    assert burn() == (False, None, "none")


def test_burn_soon_horizon_follows_the_calendar_reset_across_a_dst_gap(board):
    """No weekly report: the calendar entry's reset (02:30 Paris on the clock-change night, 01:30Z) is the horizon."""
    clock, settings, _ = board
    settings(reset_schedule={"timezone": "Europe/Paris", "accounts": {"claude": [{"weekday": "sun", "time": "02:30"}]}})
    reset = at("2026-03-29T01:30:00Z")
    clock.now = reset - schedule.BURN_BEFORE_RESET_HOURS * HOUR
    put("claude", 40, clock.now + 600, "five_hour")
    assert burn() == (True, pytest.approx(6.0), "schedule")
    clock.now -= 1
    put("claude", 40, clock.now + 600, "five_hour")
    assert burn()[0] is False                                                   # 6h and one second away
    clock.now = reset - 3 * HOUR - 1
    assert quota.view()["accounts"]["claude"]["hoursToReset"] > 0


def test_burn_soon_with_a_reported_weekly_reset_overrides_the_calendar_horizon(board):
    clock, settings, _ = board
    settings(reset_schedule={"timezone": "Europe/Paris", "accounts": {"claude": [{"weekday": "sun", "time": "02:30"}]}})
    reset = at("2026-03-29T01:30:00Z")
    clock.now = reset - 5 * HOUR
    put("claude", 40, clock.now + 600, "five_hour")
    put("claude", 40, reset + 2 * HOUR, "seven_day")                            # the provider says later than the calendar
    assert burn() == (False, pytest.approx(7.0), "live")                        # 5h + 2h, not the calendar's 5h
    put("claude", 40, reset + HOUR - 1, "seven_day")
    assert burn()[0] is True


# ---- quota_report.py --json agrees with the board's own view ---------------------------------------------------------

def stamp(secs):
    return datetime.fromtimestamp(secs, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def report(data, settings_file, *extra):
    got = subprocess.run([sys.executable, "-I", str(SCRIPT), str(data), "--settings", str(settings_file), *extra],
                         capture_output=True, text=True, timeout=120)
    assert got.returncode == 0, got.stderr
    return got.stdout


@pytest.mark.parametrize(("hours", "expected"), [(5.9, True), (6.1, False)])
def test_quota_report_json_burn_soon_matches_the_horizon(tmp_path, hours, expected):
    now = datetime.now(UTC).timestamp()
    data = tmp_path / "data"
    data.mkdir()
    windows = {name: {"window": name, "used": 40.0, "resets": stamp(now + hours * HOUR), "status": "allowed",
                      "at": stamp(now), "source": "stream"} for name in ("five_hour", "seven_day")}
    SqliteBoardStore(data / "board.db").write_state(
        {"threads": {}, "messages": [], "permissions": [], "quota": {"claude": windows}})
    settings = tmp_path / "board-settings.json"
    settings.write_text(json.dumps({"continuity": {"enabled": True}}))
    rows = {r["subscription"]: r for r in json.loads(report(data, settings, "--json"))["subscriptions"]}
    claude = rows["claude"]
    assert claude["burnSoon"] is expected
    assert claude["resetSource"] == "live" and abs(claude["hoursToReset"] - hours) < 0.01
    assert claude["nextExpectedReset"] == stamp(now + hours * HOUR)
    assert claude["usedPct"] == 40.0 and claude["level"] == "green"
    text = report(data, settings)
    line = next(row for row in text.splitlines() if row.startswith("claude")).split()
    assert line[line.index("live") + 2] == str(expected).lower()                 # the table's burnSoon column
    for name in ("antigravity", "codex", "pi"):
        assert rows[name]["burnSoon"] == "unreported" and rows[name]["level"] == "unreported"


def test_quota_report_json_uses_the_calendar_for_a_window_without_a_reported_reset(tmp_path):
    now = datetime.now(UTC).timestamp()
    data = tmp_path / "data"
    data.mkdir()
    reading = {"window": "five_hour", "used": 30.0, "resets": "", "status": "allowed", "at": stamp(now), "source": "stream"}
    SqliteBoardStore(data / "board.db").write_state(
        {"threads": {}, "messages": [], "permissions": [], "quota": {"claude": {"five_hour": reading}}})
    settings = tmp_path / "board-settings.json"
    anchor = datetime.fromtimestamp(now - 3 * HOUR, UTC).isoformat()          # next reset: 2h on, from a 5h period
    settings.write_text(json.dumps({"continuity": {"enabled": True, "reset_schedule": {
        "timezone": "America/New_York", "accounts": {"claude": [{"interval_hours": 5, "anchor": anchor}]}}}}))
    claude = {r["subscription"]: r for r in json.loads(report(data, settings, "--json"))["subscriptions"]}["claude"]
    assert claude["resetSource"] == "schedule" and abs(claude["hoursToReset"] - 2) < 0.01
    assert claude["burnSoon"] is True and claude["level"] == "green"
    assert datetime.fromisoformat(claude["nextExpectedReset"].replace("Z", "+00:00")).timestamp() == pytest.approx(
        now + 2 * HOUR, abs=5)
