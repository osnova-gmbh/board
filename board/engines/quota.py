"""Usage windows an agent CLI reports, and the plain arithmetic on them. Pure: no board state, no lock, no settings, no
board imports above the engines (board/quota.py keeps the readings in store.state["quota"], decides what to do about
them and re-exports these under its old names).

  samples(ev)                  the usage windows a stream line names: Claude's rate_limit_event, Codex's token_count and
                               its app-server account/rateLimits/updated ([{"window", "used", "resets", "status"?}])
  agy_samples(data)            the same for `agy usage --json`
  live(box, now, max_age)      the readings of an account that still count (their reset hasn't passed), marked stale
  window_rank(w, yellow, red)  0, 1 or 2 (green, yellow, red) for one window
  level_of(account, ...)       the account's level from its most used window
  burn_rate(used, old, age, red)  how fast a window fills between two readings, and the minutes left to Red
  spare(current, now, calendar)   when the last window resets and how much of the allowance is still unused"""
import datetime
import math
import time
from typing import Any

from .caps import CLAUDE, CODEX
from .limits import secs

MARGIN_SECS = 90                      # a window counts this long past its reset, then it is gone
HOLD_SECS = 81 * 60                   # a stale reading without a reported reset keeps its level this long: the longest
                                      # calm probe interval plus the waits of three failed refreshes
LEVELS = ("green", "yellow", "red")


def num(v: Any) -> float | None:
    try:
        n = float(v) if v is not None and v != "" else None
        return n if n is not None and math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def epoch(v: Any) -> float:
    """A reset as Unix seconds: epoch seconds (or milliseconds), or an ISO stamp; 0 when none."""
    n = num(v)
    if n is not None:
        return n / 1000 if n > 1e12 else n
    if isinstance(v, str):
        try:
            dt = datetime.datetime.fromisoformat(v)
            return dt.timestamp() if dt.tzinfo else 0.0
        except (ValueError, OverflowError, OSError):
            pass
    return 0.0


# ---- reading ---------------------------------------------------------------------------------------------------------

def claude_samples(ev: dict[str, Any]) -> list[dict[str, Any]]:
    info = ev.get("rate_limit_info") or ev.get("rateLimitInfo") or {}
    if not isinstance(info, dict):
        return []
    out: list[dict[str, Any]] = []
    status = str(info.get("status") or "")
    wins = info.get("unifiedWindows") or info.get("unified_windows") or {}
    if isinstance(wins, dict):
        for name, w in wins.items():
            if isinstance(w, dict) and (util := num(w.get("utilization"))) is not None:
                out.append({"window": str(name), "used": util * 100,
                            "resets": epoch(w.get("resetsAt") or w.get("resets_at"))})
    name = str(info.get("rateLimitType") or info.get("rate_limit_type") or "")
    util = num(info.get("utilization"))
    resets = epoch(info.get("resetsAt") or info.get("resets_at"))
    if util is not None or status in ("allowed_warning", "rejected"):
        win = name or "unified"
        out = [w for w in out if w["window"] != win]
        out.append({"window": win, "used": (util * 100) if util is not None else None, "resets": resets, "status": status})
    return out


def codex_windows(rl: Any, camel: bool, now: float | None = None) -> list[dict[str, Any]]:
    if not isinstance(rl, dict):
        return []
    out: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        w = rl.get(slot)
        if not isinstance(w, dict):
            continue
        used = num(w.get("usedPercent" if camel else "used_percent"))
        if used is None:
            continue
        mins = num(w.get("windowDurationMins" if camel else "window_minutes"))
        resets = epoch(w.get("resetsAt" if camel else "resets_at"))
        if not resets and (left := num(w.get("resets_in_seconds"))) is not None:
            resets = (time.time() if now is None else now) + left
        out.append({"window": f"{int(mins)}m" if mins else slot, "used": used, "resets": resets})
    return out


def samples(ev: Any, now: float | None = None) -> list[dict[str, Any]]:
    """The usage windows a stream line names: [{"window", "used" (percent or None), "resets" (epoch), "status"?}].
    `now` places a reset given only in seconds from now (the clock of the moment when None)."""
    if not isinstance(ev, dict):
        return []
    if ev.get("type") == "rate_limit_event":
        return claude_samples(ev)
    p = ev.get("payload") if ev.get("type") == "event_msg" else ev
    if isinstance(p, dict) and p.get("type") == "token_count":
        return codex_windows(p.get("rate_limits"), camel=False, now=now)
    res = ev.get("result")
    if ev.get("method") == "account/rateLimits/updated" or (isinstance(res, dict) and ("rateLimits" in res or "rateLimitsByLimitId" in res)):
        body = ev.get("params") if ev.get("method") else res
        by_id = body.get("rateLimitsByLimitId") if isinstance(body, dict) else None
        rl = (by_id or {}).get(CODEX) if isinstance(by_id, dict) else None
        return codex_windows(rl or (body.get("rateLimits") if isinstance(body, dict) else None), camel=True, now=now)
    return []


def agy_samples(data: Any) -> list[dict[str, Any]]:
    """Read usage command buckets, keeping groups with the same window distinct."""
    if isinstance(data, dict):
        if data.get("status", "SUCCESS") != "SUCCESS":
            return []
        command = data.get("command", {})
        if isinstance(command, dict):
            data = command.get("data", data)
    if isinstance(data, dict) and isinstance(data.get("groups"), list):
        buckets = []
        for group in data["groups"]:
            if not isinstance(group, dict) or group.get("disabled") or not isinstance(group.get("buckets"), list):
                continue
            for bucket in group["buckets"]:
                if isinstance(bucket, dict) and not bucket.get("disabled"):
                    key = bucket.get("id")
                    if not key and group.get("name") and bucket.get("window"):
                        key = f"{group['name']}:{bucket['window']}"
                    if key:
                        buckets.append(dict(bucket, name=key))
        data = buckets
    rows = data.get("quotas", data.get("limits", [])) if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rows = [dict(v, name=k) for k, v in rows.items() if isinstance(v, dict)]
    got = []
    if not isinstance(rows, list):
        return []
    for row in rows:
        if not isinstance(row, dict):
            continue
        fraction = num(row.get("remaining_fraction", row.get("remainingFraction")))
        name = row.get("name") or row.get("model_group") or row.get("modelGroup")
        if fraction is None and (percent := num(row.get("remaining_percent"))) is not None:
            fraction = percent / 100
        if fraction is not None and 0 <= fraction <= 1 and name:
            got.append({"window": str(name)[:100], "used": round(100 * (1 - fraction), 5),
                        "resets": epoch(row.get("reset_time") or row.get("resetTime"))})
    return got


# ---- judging ---------------------------------------------------------------------------------------------------------

def burn_rate(used: float, old: float, age: float, red: float) -> dict[str, float]:
    """Two readings of one window period `age` seconds apart: percent per hour, and while it fills the minutes to Red."""
    if age <= 0:
        return {}
    rate = (used - old) * 3600 / age
    out = {"pctPerHour": round(rate, 3)}
    if rate > 0:
        out["estMinutesToRed"] = round(max(0, red - used) * 60 / rate, 1)
    return out


def live(box: dict[str, Any], now: float, max_age: float) -> dict[str, dict[str, Any]]:
    """The readings that still count (their reset hasn't passed), each marked stale (older than max_age) or measured."""
    out: dict[str, dict[str, Any]] = {}
    for name, w in box.items():
        if not isinstance(w, dict):
            continue
        r = secs(str(w.get("resets") or ""))
        if r and now >= r + MARGIN_SECS:
            continue                               # the window reset: what it said is over
        age = now - secs(str(w.get("at", "")))
        stale = age > max_age
        item = dict(w, stale=stale, confidence="stale" if stale else "measured")
        if stale:
            item.pop("pctPerHour", None)
            item.pop("estMinutesToRed", None)
            # Usage cannot fall before a reset: the reading still bounds it until then, or between refreshes.
            item["held"] = bool(r) or age <= HOLD_SECS
        out[str(name)] = item
    return out


def window_rank(w: dict[str, Any], yellow: float, red: float) -> int:
    used = num(w.get("used"))
    status = w.get("status")
    if status == "rejected" or (used is not None and used >= red):
        return 2
    return int(status == "allowed_warning" or (used is not None and used >= yellow))


def level_of(account: str, current: dict[str, dict[str, Any]], yellow: float, red: float, *, hold: bool = False) -> str:
    """The level of the most used window. A stale one counts only while held with `hold`; otherwise a stale Claude
    window with a reported reset counts as Yellow at most and any other stale window as Green."""
    worst = 0
    for w in current.values():
        lv = window_rank(w, yellow, red)
        if w.get("stale") and not (hold and w.get("held")):
            lv = min(lv, 1) if account == CLAUDE and w.get("resets") else 0
        worst = max(worst, lv)
    return LEVELS[worst]


def spare(current: dict[str, dict[str, Any]], now: float, calendar: float | None) -> dict[str, Any]:
    """When the last window of an account resets and what it has left. `calendar` is when every reset calendar entry
    has reset once more (None when it has none); a window without a reported reset counts as that time. `unusedPct`
    (the smallest headroom) needs a fresh measurement of every window that still counts. `fullResetHours` is None
    when nothing is read or a window resets right now (its next period is not known yet); `estimated` says the last
    reset comes from the calendar."""
    used: float | None = None
    last, estimated, measured = 0.0, False, True
    for row in current.values():
        value = num(row.get("used"))
        stamp = epoch(row.get("resets"))
        if stamp and stamp <= now:
            last, measured = math.inf, False   # resetting right now: its next period is not known yet
            continue
        if row.get("stale") or value is None:
            measured = False
        else:
            used = value if used is None else max(used, value)
        until = stamp or calendar or math.inf
        if until > last:
            last, estimated = until, not stamp
    if calendar is not None and calendar > last:
        last, estimated = calendar, True       # a calendar entry resets after every window read so far
    return {"unusedPct": 100 - used if used is not None and measured else None, "measured": measured,
            "fullResetHours": (last - now) / 3600 if current and math.isfinite(last) else None, "estimated": estimated}
