from datetime import datetime

import pytest

from board import reset_schedule as schedule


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
    live = (at("2026-12-26T20:00:00Z"),)
    now = at("2026-12-26T08:00:00Z")
    assert schedule.next_expected_reset("claude", now, settings=settings, live=live) == ("2026-12-26T20:00:00Z", 12, "live")
    assert schedule.next_expected_reset("claude", now, settings=settings).stamp == "2026-12-27T08:00:00Z"
    for reset in (now, live[0]):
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
    assert schedule.next_expected_reset("claude", now, settings=settings, live=(at(anchor),)) == expected
    assert schedule.next_expected_reset("claude", now, settings=settings) == (None, None, "none")


@pytest.mark.parametrize("value", [
    [], {"timezone": "../invalid"}, {"accounts": []}, {"accounts": {"claude": "sat"}},
    calendar({"weekday": "sat", "time": "24:00"})["reset_schedule"],
    calendar({"weekday": "bad", "time": "08:00"})["reset_schedule"],
    calendar({"interval_hours": True})["reset_schedule"],
    calendar({"interval_hours": float("inf")})["reset_schedule"],
    calendar({"interval_hours": 5, "anchor": "2026-12-26T08:00:00"})["reset_schedule"],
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
