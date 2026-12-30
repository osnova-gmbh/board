from datetime import datetime

import pytest

from board import reset_schedule as schedule

KNOWN = ("claude", "codex", "antigravity", "pi")


def at(stamp):
    return datetime.fromisoformat(stamp).timestamp()


def calendar(*windows, timezone="UTC"):
    return {"reset_schedule": {"timezone": timezone, "accounts": {"claude": list(windows)}}}


@pytest.mark.parametrize(("now", "expected", "hours"), [
    ("2026-03-27T09:00:00Z", "2026-03-28T07:00:00Z", 22),
    ("2026-03-29T06:00:00Z", "2026-04-04T06:00:00Z", 144),
    ("2026-10-25T06:00:00Z", "2026-10-31T07:00:00Z", 145),
])
def test_weekly_reset_keeps_local_time_across_week_rollover_and_dst(now, expected, hours):
    settings = calendar({"weekday": "sat", "time": "08:00"}, timezone="Europe/Paris")
    assert schedule.next_expected_reset("claude", at(now), settings=settings) == (expected, hours, "schedule")


@pytest.mark.parametrize(("now", "expected"), [
    ("2026-03-29T00:00:00Z", "2026-03-29T01:30:00Z"),
    ("2026-10-25T00:00:00Z", "2026-10-25T00:30:00Z"),
    ("2026-10-25T00:45:00Z", "2026-11-01T01:30:00Z"),
])
def test_weekly_reset_resolves_missing_and_repeated_local_times(now, expected):
    settings = calendar({"weekday": "sun", "time": "02:30"}, timezone="Europe/Paris")
    assert schedule.next_expected_reset("claude", at(now), settings=settings).stamp == expected


def test_probe_window_includes_either_live_or_calendar_reset_at_both_boundaries():
    settings = calendar({"weekday": "sat", "time": "08:00"}, {"weekday": "sun", "time": "08:00"})
    live = {"unified": at("2026-12-26T20:00:00Z")}
    now = at("2026-12-26T08:00:00Z")
    assert schedule.next_expected_reset("claude", now, settings=settings, live=live) == ("2026-12-26T20:00:00Z", 12, "live")
    assert schedule.next_expected_reset("claude", now, settings=settings).stamp == "2026-12-27T08:00:00Z"
    for reset in (now, live["unified"]):
        for delta, inside in ((-901, False), (-900, True), (0, True), (5400, True), (5401, False)):
            assert schedule.in_reset_window("claude", reset + delta, settings=settings, live=live) is inside


def test_rolling_reset_uses_an_explicit_anchor_or_reported_reset():
    now = at("2026-12-26T03:30:00Z")
    anchor = "2026-12-26T05:00:00+02:00"
    settings = calendar({"interval_hours": 5, "anchor": anchor})
    expected = ("2026-12-26T08:00:00Z", 4.5, "schedule")
    assert schedule.next_expected_reset("claude", now, settings=settings) == expected
    assert schedule.in_reset_window("claude", now, settings=settings)
    settings = calendar({"interval_hours": 5})
    assert schedule.next_expected_reset("claude", now, settings=settings, live={"five_hour": at(anchor)}) == expected
    assert schedule.next_expected_reset("claude", now, settings=settings) == (None, None, "none")


@pytest.mark.parametrize(("short", "weekly"), [("300m", "10080m"), ("five_hour", "seven_day")])
def test_rolling_reset_follows_the_reported_window_of_its_own_length(short, weekly):
    settings = calendar({"interval_hours": 5})
    live = {short: at("2026-12-28T12:00:00Z"), weekly: at("2027-01-02T09:00:00Z")}
    for clock, inside in (("08:50", False), ("09:00", False), ("11:45", True), ("12:00", True), ("13:00", True),
                          ("14:00", False), ("16:45", True)):
        now = at(f"2026-12-28T{clock}:00Z")
        assert schedule.in_reset_window("claude", now, settings=settings, live=live, include_live=False) is inside, clock
    now = at("2026-12-28T13:00:00Z")
    assert schedule.last_scheduled("claude", now, settings=settings, live=live) == at("2026-12-28T17:00:00Z")
    weekly_only = {weekly: live[weekly]}   # No window of its length: no estimate, at most five hours away.
    assert not any(schedule.in_reset_window("claude", now + h * 3600, settings=settings, live=weekly_only,
                                            include_live=False) for h in range(24))
    assert schedule.next_expected_reset("claude", now, settings=settings, live=weekly_only).source == "live"
    assert schedule.last_scheduled("claude", now, settings=settings, live=weekly_only) == now + 5 * 3600


@pytest.mark.parametrize(("name", "hours"), [
    ("300m", 5), ("10080m", 168), ("five_hour", 5), ("seven_day", 168), ("seven_day_opus", 168), ("weekly", 168),
    ("gemini:5h", 5), ("Daily", 24), ("unified", None), ("short", None), ("1month", None), ("b", None)])
def test_window_length_comes_from_the_reported_window_name(name, hours):
    assert schedule.window_hours(name) == hours


def test_next_expected_reset_is_the_earliest_of_reported_and_calendar_resets():
    weekly = calendar({"weekday": "sat", "time": "08:00"})
    now = at("2026-12-26T07:00:00Z")
    assert schedule.next_expected_reset("claude", now, settings=weekly, live={"five_hour": at("2026-12-26T11:00:00Z")}) == (
        "2026-12-26T08:00:00Z", 1, "schedule")
    now = at("2026-12-26T08:30:00Z")   # The provider's weekly reset stands in for the calendar's weekly entry.
    assert schedule.next_expected_reset("claude", now, settings=weekly, live={"seven_day": at("2026-12-26T09:00:00Z")}) == (
        "2026-12-26T09:00:00Z", 0.5, "live")
    rolling = calendar({"interval_hours": 5, "anchor": "2026-12-26T05:00:00Z"})
    now = at("2026-12-26T07:48:00Z")
    assert schedule.next_expected_reset("claude", now, settings=rolling, live={"seven_day": at("2027-01-02T09:00:00Z")}) == (
        "2026-12-26T10:00:00Z", 2.2, "schedule")


def test_runtime_keeps_the_usable_part_of_a_hand_edited_calendar():
    settings = {"reset_schedule": {"accounts": {
        "claude": [{"weekday": "sat", "time": "08:00"}],
        "codex": [{"weekday": "Thu", "time": "08:00"}, {"weekday": "sat", "time": "20:00"}],
        "antigravity": [{"weekday": "Thu", "time": "8:00"}], "agy": [{"weekday": "sat", "time": "08:00"}]}}}
    now = at("2026-12-26T07:50:00Z")
    assert schedule.next_expected_reset("claude", now, settings=settings).stamp == "2026-12-26T08:00:00Z"
    assert schedule.in_reset_window("claude", now, settings=settings)
    assert schedule.next_expected_reset("codex", now, settings=settings).stamp == "2026-12-26T20:00:00Z"
    assert schedule.accounts(settings, KNOWN) == {"claude", "codex"}
    problem = schedule.problem(settings, KNOWN)
    assert problem == schedule.validate(settings["reset_schedule"], KNOWN)
    assert "Name the account antigravity, claude, codex or pi, not agy" in problem
    assert "For codex" in problem and "For antigravity" in problem
    assert "agy" not in schedule.problem(settings)   # (only the board knows its accounts)
    assert schedule.problem(calendar({"weekday": "sat", "time": "08:00"})) == ""


@pytest.mark.parametrize("value", [
    [], {"timezone": "../invalid"}, {"accounts": []}, {"accounts": {"claude": "sat"}},
    calendar({"weekday": "sat", "time": "24:00"})["reset_schedule"],
    calendar({"weekday": "bad", "time": "08:00"})["reset_schedule"],
    calendar({"interval_hours": True})["reset_schedule"],
    calendar({"interval_hours": float("inf")})["reset_schedule"],
    calendar({"interval_hours": 5, "anchor": "2026-12-26T08:00:00"})["reset_schedule"],
    calendar({"interval_hours": 1.75, "anchor": "2026-12-26T08:00:00Z"})["reset_schedule"],
    {"accounts": {"Claude": [{"weekday": "sat", "time": "08:00"}]}},
])
def test_malformed_calendar_fails_validation_and_runtime_keeps_working(value):
    assert schedule.validate(value)
    settings = {"reset_schedule": value}
    now = at("2026-12-26T08:00:00Z")
    assert schedule.next_expected_reset("claude", now, settings=settings) == (None, None, "none")
    assert not schedule.in_reset_window("claude", now, settings=settings)


def test_default_and_clamped_fast_probe_intervals():
    assert schedule.near_probe_minutes({}) == 5
    assert schedule.near_probe_minutes({"reset_probe_minutes": 1}) == 2
    assert schedule.near_probe_minutes({"reset_probe_minutes": 99}) == 30
    assert schedule.near_probe_minutes({"reset_probe_minutes": "nan"}) == 5
