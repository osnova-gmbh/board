"""Subscription reset calculations, independent of engine and persistence code.

Weekly windows use local wall time. During a fall-back overlap the first occurrence
counts; during a spring-forward gap the time moves forward by the gap. Rolling
windows use elapsed hours from an explicit ISO anchor or the last reported reset.
"""

import datetime as dt
import math
import re
from collections.abc import Iterable
from typing import Any, Literal, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
PROBE_MINUTES = 45
RESET_PROBE_MINUTES = 5
BURN_BEFORE_RESET_HOURS = 6


class Reset(NamedTuple):
    stamp: str | None
    hours: float | None
    source: Literal["live", "schedule", "none"]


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


def _calendar(value: Any) -> tuple[dt.tzinfo, dict[str, list[dict[str, Any]]]]:
    """Validate settings from both the settings API and hand-edited JSON."""
    if not isinstance(value, dict) or value.keys() - {"timezone", "accounts"}:
        raise ValueError("Use an object with timezone and accounts")
    zone = value.get("timezone", "UTC")
    if not isinstance(zone, str):
        raise ValueError("Use a time zone name such as UTC")
    try:
        tz: dt.tzinfo = dt.UTC if zone == "UTC" else ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Use a valid time zone name") from exc
    accounts = value.get("accounts", {})
    if not isinstance(accounts, dict):
        raise ValueError("Use an object of accounts and their reset windows")
    for account, windows in accounts.items():
        if not isinstance(account, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", account) or not isinstance(windows, list):
            raise ValueError("Give each account a list of reset windows")
        for w in windows:
            if isinstance(w, dict) and w.keys() == {"weekday", "time"}:
                clock = w["time"]
                if w["weekday"] in WEEKDAYS and isinstance(clock, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
                    continue
            if isinstance(w, dict) and "interval_hours" in w and w.keys() <= {"interval_hours", "anchor"}:
                hours = w["interval_hours"]
                if (isinstance(hours, (int, float)) and 0 < _number(hours, 0) <= 87600
                        and hours * 3600 >= 1 and ("anchor" not in w or _instant(w["anchor"]) > 0)):
                    continue
            raise ValueError("Use weekday (mon–sun) and time (HH:MM), or interval_hours with an optional ISO anchor including its offset")
    return tz, accounts


def validate(value: Any) -> str:
    try:
        _calendar(value)
    except ValueError as exc:
        return str(exc)
    return ""


def accounts(settings: dict[str, Any]) -> set[str]:
    try:
        return set(_calendar(settings.get("reset_schedule", {}))[1])
    except ValueError:
        return set()


def _scheduled(account: str, now: float, settings: dict[str, Any], live: tuple[float, ...]) -> Iterable[float]:
    for stamps in _by_entry(account, now, settings, live):
        yield from stamps


def _by_entry(account: str, now: float, settings: dict[str, Any], live: tuple[float, ...]) -> list[list[float]]:
    try:
        tz, calendar = _calendar(settings.get("reset_schedule", {}))
    except ValueError:
        return []
    return [list(_entry_resets(window, now, tz, live)) for window in calendar.get(account, [])]


def _entry_resets(window: dict[str, Any], now: float, tz: dt.tzinfo, live: tuple[float, ...]) -> Iterable[float]:
    if "interval_hours" in window:
        anchor = _instant(window["anchor"]) if "anchor" in window else max(live, default=0)
        if anchor:
            period = window["interval_hours"] * 3600
            before = anchor + math.floor((now - anchor) / period) * period
            yield before
            yield before + period
    else:
        today = dt.datetime.fromtimestamp(now, tz).date()
        offset = (WEEKDAYS.index(window["weekday"]) - today.weekday()) % 7
        clock = dt.time.fromisoformat(window["time"])
        for days in (offset - 7, offset, offset + 7):
            yield dt.datetime.combine(today + dt.timedelta(days=days), clock, tz).timestamp()


def reported_resets(windows: dict[str, Any]) -> tuple[float, ...]:
    """Passed timestamps still count for probing and can anchor a rolling estimate."""
    return tuple(stamp for w in windows.values() if isinstance(w, dict) and (stamp := _instant(w.get("resets"))) > 0)


def last_scheduled(account: str, now: float, *, settings: dict[str, Any], live: tuple[float, ...] = ()) -> float | None:
    """When every calendar entry of the account has reset once more: the latest of the entries' next resets. None
    without entries, or while one of them cannot be placed yet (a rolling window with no anchor and no reported reset)."""
    upcoming = [min((s for s in stamps if s > now), default=None) for stamps in _by_entry(account, now, settings, live)]
    if not upcoming or any(s is None for s in upcoming):
        return None
    return max(s for s in upcoming if s is not None)


def next_expected_reset(account: str, now: float, *, settings: dict[str, Any], live: tuple[float, ...] = ()) -> Reset:
    """The next reported reset, or a calendar estimate when no future reset was reported."""
    next_live = min((stamp for stamp in live if stamp > now), default=None)
    if next_live is not None:
        return Reset(_utc(next_live), (next_live - now) / 3600, "live")
    next_scheduled = min((stamp for stamp in _scheduled(account, now, settings, live) if stamp > now), default=None)
    if next_scheduled is not None:
        return Reset(_utc(next_scheduled), (next_scheduled - now) / 3600, "schedule")
    return Reset(None, None, "none")


def _utc(stamp: float) -> str:
    return dt.datetime.fromtimestamp(stamp, dt.UTC).isoformat().replace("+00:00", "Z")


def in_reset_window(account: str, now: float, before_mins: float = 15, after_mins: float = 90, *,
                    settings: dict[str, Any], live: tuple[float, ...] = (), include_live: bool = True) -> bool:
    start, end = now - after_mins * 60, now + before_mins * 60
    return ((include_live and any(start <= stamp <= end for stamp in live))
            or any(start <= stamp <= end for stamp in _scheduled(account, now, settings, live)))


def probe_minutes(settings: dict[str, Any]) -> float:
    minutes = _number(settings.get("probe_minutes"), PROBE_MINUTES)
    return min(60, max(30, minutes)) if minutes > 0 else 0


def near_probe_minutes(settings: dict[str, Any]) -> float:
    return min(30, max(2, _number(settings.get("reset_probe_minutes"), RESET_PROBE_MINUTES)))


def burn_hours(settings: dict[str, Any]) -> float:
    return max(0, _number(settings.get("burn_before_reset_hours"), BURN_BEFORE_RESET_HOURS))
