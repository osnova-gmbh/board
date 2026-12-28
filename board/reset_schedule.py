"""Subscription reset calculations, independent of engine and persistence code.

Weekly windows use local wall time. During a fall-back overlap the first occurrence
counts; during a spring-forward gap the time moves forward by the gap. Rolling
windows use elapsed hours from an explicit ISO anchor or the last reported reset of a
usage window of the same length. A reset reported for a window of an entry's length
stands in for that entry's estimate: the provider knows better than the calendar.
"""

import datetime as dt
import math
import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any, Literal, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MIN_INTERVAL_HOURS = 2          # a shorter rolling window would leave no calm time between its reset windows
WEEK_HOURS = 168
PROBE_MINUTES = 45
RESET_PROBE_MINUTES = 5
BURN_BEFORE_RESET_HOURS = 6
WINDOW_RULE = ("use weekday (mon–sun) and time (HH:MM), or interval_hours (2 or more) with an optional ISO anchor "
               "including its offset")
_UNITS = {"m": 1 / 60, "h": 1, "d": 24, "w": WEEK_HOURS}
_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "twelve": 12}
_NAMED = {"hourly": 1, "daily": 24, "weekly": WEEK_HOURS}
_LENGTH = re.compile(rf"(\d+(?:\.\d+)?|{'|'.join(_NUMBERS)})[ _-]?(minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w)(?![a-z])")


class Reset(NamedTuple):
    stamp: str | None
    hours: float | None
    source: Literal["live", "schedule", "none"]


class Calendar(NamedTuple):
    tz: dt.tzinfo
    accounts: dict[str, list[dict[str, Any]]]
    problems: tuple[str, ...]


def _number(value: Any, default: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return n if math.isfinite(n) and not isinstance(value, bool) else default


def _instant(value: Any) -> float:
    if not isinstance(value, str):
        return 0
    try:
        stamp = dt.datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo else 0
    except (ValueError, OverflowError, OSError):
        return 0


def _usable(w: Any) -> bool:
    if not isinstance(w, dict):
        return False
    if w.keys() == {"weekday", "time"}:
        clock = w["time"]
        return (w["weekday"] in WEEKDAYS and isinstance(clock, str)
                and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock) is not None)
    return ("interval_hours" in w and w.keys() <= {"interval_hours", "anchor"}
            and isinstance(w["interval_hours"], (int, float))
            and MIN_INTERVAL_HOURS <= _number(w["interval_hours"], 0) <= 87600
            and ("anchor" not in w or _instant(w["anchor"]) > 0))


def _parse(value: Any, known: Collection[str] | None = None) -> Calendar:
    """The usable windows of a calendar from the settings API or hand-edited JSON, and what is wrong with the rest
    (with `known`, an account name outside it too). The settings API refuses a calendar with any problem (validate);
    a hand-edited one keeps its usable windows, and problem() says what was left out."""
    def broken(why: str) -> Calendar:
        return Calendar(dt.UTC, {}, (why,))

    if not isinstance(value, dict) or value.keys() - {"timezone", "accounts"}:
        return broken("Use an object with timezone and accounts")
    zone = value.get("timezone", "UTC")
    if not isinstance(zone, str):
        return broken("Use a time zone name such as UTC")
    try:
        tz: dt.tzinfo = dt.UTC if zone == "UTC" else ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        return broken("Use a valid time zone name")
    listed = value.get("accounts", {})
    if not isinstance(listed, dict):
        return broken("Use an object of accounts and their reset windows")
    usable: dict[str, list[dict[str, Any]]] = {}
    problems: list[str] = []
    for account, windows in listed.items():
        if not isinstance(account, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", account) or (
                known is not None and account not in known):
            names = sorted(known or ())
            problems.append((f"Name the account {', '.join(names[:-1])} or {names[-1]}" if len(names) > 1
                             else "Use a lowercase account name") + f", not {str(account)[:40]}")
        elif not isinstance(windows, list):
            problems.append(f"Give {account} a list of reset windows")
        else:
            usable[account] = [w for w in windows if _usable(w)]
            if len(usable[account]) < len(windows):
                problems.append(f"For {account}, {WINDOW_RULE}")
    return Calendar(tz, usable, tuple(problems))


def validate(value: Any, known: Collection[str] | None = None) -> str:
    return "; ".join(_parse(value, known).problems)


def problem(settings: dict[str, Any], known: Collection[str] | None = None) -> str:
    """Why part of the configured calendar is left out; '' when all of it is used."""
    return validate(settings.get("reset_schedule", {}), known)


def accounts(settings: dict[str, Any], known: Collection[str] | None = None) -> set[str]:
    calendar = _parse(settings.get("reset_schedule", {}), known)
    return {account for account, windows in calendar.accounts.items() if windows}


def window_hours(name: str) -> float | None:
    """The length of a reported usage window from its name: '300m', 'five_hour', 'seven_day_opus', 'weekly' or a
    'group:5h' bucket. None when the name does not say."""
    key = str(name).lower().rsplit(":", 1)[-1].strip()
    if key in _NAMED:
        return _NAMED[key]
    found = _LENGTH.match(key)
    if not found:
        return None
    return (_NUMBERS.get(found[1]) or float(found[1])) * _UNITS[found[2][0]]


def _covers(name: str, hours: float) -> bool:
    length = window_hours(name)
    return length is not None and abs(length - hours) < 1 / 60


def _scheduled(account: str, now: float, settings: dict[str, Any], live: Mapping[str, float]) -> Iterable[float]:
    for _, stamps in _by_entry(account, now, settings, live):
        yield from stamps


def _by_entry(account: str, now: float, settings: dict[str, Any],
              live: Mapping[str, float]) -> list[tuple[float, list[float]]]:
    """Each calendar entry of the account: its length in hours and its resets around now."""
    calendar = _parse(settings.get("reset_schedule", {}))
    return [(float(window.get("interval_hours", WEEK_HOURS)), list(_entry_resets(window, now, calendar.tz, live)))
            for window in calendar.accounts.get(account, [])]


def _entry_resets(window: dict[str, Any], now: float, tz: dt.tzinfo, live: Mapping[str, float]) -> Iterable[float]:
    if "interval_hours" in window:
        period = window["interval_hours"] * 3600
        anchor = _instant(window["anchor"]) if "anchor" in window else max(
            (stamp for name, stamp in live.items() if _covers(name, window["interval_hours"])), default=0)
        if anchor:
            before = anchor + math.floor((now - anchor) / period) * period
            yield before
            yield before + period
    else:
        today = dt.datetime.fromtimestamp(now, tz).date()
        offset = (WEEKDAYS.index(window["weekday"]) - today.weekday()) % 7
        clock = dt.time.fromisoformat(window["time"])
        for days in (offset - 7, offset, offset + 7):
            yield dt.datetime.combine(today + dt.timedelta(days=days), clock, tz).timestamp()


def reported_resets(windows: Mapping[str, Any]) -> dict[str, float]:
    """The reset each usage window reported, by window name. Passed ones still count for probing and can anchor a
    rolling estimate of a window of their length."""
    return {str(name): stamp for name, w in windows.items()
            if isinstance(w, dict) and (stamp := _instant(w.get("resets"))) > 0}


def _next_resets(account: str, now: float, settings: dict[str, Any],
                 live: Mapping[str, float]) -> list[tuple[float, float | None, bool]]:
    """Each calendar entry's length, next reset and whether that reset was reported: a window of the entry's length
    that reported a reset still ahead gives that reset, otherwise the calendar estimates it (None while a rolling
    entry cannot be placed yet: no anchor and no reported window of its length)."""
    out: list[tuple[float, float | None, bool]] = []
    for hours, stamps in _by_entry(account, now, settings, live):
        reported = [stamp for name, stamp in live.items() if stamp > now and _covers(name, hours)]
        out.append((hours, min(reported), True) if reported
                   else (hours, min((s for s in stamps if s > now), default=None), False))
    return out


def last_scheduled(account: str, now: float, *, settings: dict[str, Any],
                   live: Mapping[str, float] | None = None) -> float | None:
    """When every calendar entry of the account has reset once more: the latest of the entries' next resets
    (_next_resets). A rolling entry that cannot be placed yet resets within its interval at the latest. None without
    entries."""
    upcoming = [now + hours * 3600 if stamp is None else stamp
                for hours, stamp, _ in _next_resets(account, now, settings, live or {})]
    return max(upcoming, default=None)


def next_expected_reset(account: str, now: float, *, settings: dict[str, Any],
                        live: Mapping[str, float] | None = None) -> Reset:
    """The earliest next reset: a reported one, or the estimate of a calendar entry for which no window of its length
    reported a reset still ahead (_next_resets)."""
    live = live or {}
    ahead: list[tuple[float, Literal["live", "schedule"]]] = [(stamp, "live") for stamp in live.values() if stamp > now]
    ahead += [(stamp, "schedule") for _, stamp, reported in _next_resets(account, now, settings, live)
              if stamp is not None and not reported]
    if not ahead:
        return Reset(None, None, "none")
    stamp, source = min(ahead)                 # ("live" sorts first: a reported reset wins a tie)
    return Reset(_utc(stamp), (stamp - now) / 3600, source)


def _utc(stamp: float) -> str:
    return dt.datetime.fromtimestamp(stamp, dt.UTC).isoformat().replace("+00:00", "Z")


def in_reset_window(account: str, now: float, before_mins: float = 15, after_mins: float = 90, *,
                    settings: dict[str, Any], live: Mapping[str, float] | None = None,
                    include_live: bool = True) -> bool:
    live = live or {}
    start, end = now - after_mins * 60, now + before_mins * 60
    return ((include_live and any(start <= stamp <= end for stamp in live.values()))
            or any(start <= stamp <= end for stamp in _scheduled(account, now, settings, live)))


def probe_minutes(settings: dict[str, Any]) -> float:
    minutes = _number(settings.get("probe_minutes"), PROBE_MINUTES)
    return min(60, max(30, minutes)) if minutes > 0 else 0


def near_probe_minutes(settings: dict[str, Any]) -> float:
    return min(30, max(2, _number(settings.get("reset_probe_minutes"), RESET_PROBE_MINUTES)))


def burn_hours(settings: dict[str, Any]) -> float:
    return max(0, _number(settings.get("burn_before_reset_hours"), BURN_BEFORE_RESET_HOURS))
