"""Recognising an agent CLI's account notices: a usage limit, a spent quota, a sign-in that no longer holds, a model the
account refuses, a lost session. Pure text work, no board imports. The board's own waiting and failover (what to do
about a notice) stays in board/limits.py and board/continuity.py, which re-export these under their old names.

  classify(engine, text)   what the end of a run says, or {}. Only a short text counts (a report that talks about
                           limits is none), and every engine has its own signatures (engines/wording.py). An
                           Antigravity cloud VM limit is the thread's (scope "thread"), never the account's
  from_log(engine, log)    the same for the CLI's own error events at the end of a run's log
  notice(text)             the reset a usage-limit notice names ('4:30am (Europe/Berlin)'), 'unknown time', or ''
  until(when, now, ...)    when to try again, as a stamp; the host passes what it knows of the account's reset
                           (known_reset: engine -> stamp, '' when the account is in)"""
import calendar
import json
import re
import time
from collections.abc import Callable
from typing import Any

from . import wording
from .caps import ANTIGRAVITY, CLAUDE, CODEX

ACCOUNT = {
    "cloud": CLAUDE,              # legacy/Claude cloud spends the Claude account
    "cloud:claude": CLAUDE,
    "cloud:codex": CODEX,
    "cloud:antigravity": ANTIGRAVITY,
    "claude-cloud": CLAUDE,
    "codex-cloud": CODEX,
    "antigravity-cloud": ANTIGRAVITY,
}
MAX_TEXT = 600                       # a longer text is a report, not the CLI's notice
VM_SCOPE = "thread"                  # continuity.THREAD_SCOPE: the thread moves on, the account is never marked out
VM_DAILY, VM_CONCURRENT = "daily_compute", "concurrent_env"
VM_MAX_TEXT = 1500                   # the cloud runner's own VM-limit error: the CLI's line plus the runner's note
VM_CONCURRENT_SECS = 10 * 60         # a running-environment refusal: the cloud lane is tried again this soon
PACIFIC = "America/Los_Angeles"      # where Antigravity's daily VM allowance resets, at midnight
SESSION = "session"                  # what ends a run on the thread's own conversation or remote session, not the account
SESSION_LOST = re.compile(r"(?i)\b(session not found|no conversation found with session id|"
                          r"cloud startup did not produce a verified remote session)\b")

# (kind, signature) per engine. Real samples, each with a fixture: tests/fixtures/continuity/<engine>-<kind>*.json
SIGNATURES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    **wording.SIGNATURES,
}
SIGNATURES["cloud"] = SIGNATURES[CLAUDE]       # legacy/Claude cloud: the runner writes its lines as Claude's
SIGNATURES["cloud:claude"] = SIGNATURES[CLAUDE]
SIGNATURES["cloud:codex"] = SIGNATURES[CODEX]
SIGNATURES["cloud:antigravity"] = SIGNATURES[ANTIGRAVITY]
SIGNATURES["claude-cloud"] = SIGNATURES[CLAUDE]
SIGNATURES["codex-cloud"] = SIGNATURES[CODEX]
SIGNATURES["antigravity-cloud"] = SIGNATURES[ANTIGRAVITY]

TRAILING_SIGNATURES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    **wording.TRAILING_SIGNATURES,
}
TRAILING_SIGNATURES["cloud:antigravity"] = TRAILING_SIGNATURES[ANTIGRAVITY]
TRAILING_SIGNATURES["antigravity-cloud"] = TRAILING_SIGNATURES[ANTIGRAVITY]

IN_MINUTES = re.compile(r"(?i)\b(?:try again|reset)s?\s+(?:in|after)\s+~?(?:(?P<h>\d+)\s*h)?\s*(?:(?P<m>\d+)\s*(?:m|min))?")

NOTICE = wording.NOTICE          # the notices of an agent CLI whose account stops: engines/wording.py
RESETS = re.compile(r"(?i)\b(?:resets?|try\s+again|until)\s+(?:at\s+|on\s+|in\s+)?(?P<when>[^\n|\"]{1,60})")
ISO = re.compile(r"\b(?P<d>\d{4}-\d{2}-\d{2})[T ](?P<t>\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(?P<z>Z|[+-]\d{2}:?\d{2})?")
SPAN = re.compile(r"(?i)\b(?P<n>\d{1,3})\s*(?P<u>d|days?|h|hours?|hrs?|m|min|mins|minutes?)\b")
SPAN_SECS = {"d": 86400, "h": 3600, "m": 60}
CLOCK = re.compile(r"(?i)\b(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)\b")
CLOCK24 = re.compile(r"\b(?P<h>[01]?\d|2[0-3]):(?P<m>[0-5]\d)\b")
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DATE = re.compile(r"(?i)\b(?P<mon>" + "|".join(MONTHS) + r")[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<year>\d{4}))?\b")
MAX_NOTICE = 300              # a longer text is a report that talks about limits, not the notice itself
RETRY_SECS = 1800             # no usable time in the notice: try again this much later
MARGIN_SECS = 90              # after the reset time, before the first try
NEAR_SECS = 6 * 3600          # a reset time that has passed today means tomorrow only when that is this near
JUST_SECS = 600               # a reset time that passed this recently: try again right away

KnownReset = Callable[[str], str]     # engine -> when its account is in again, as a stamp; '' when it is in now


def stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def secs(value: str) -> float:
    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0.0


def account(engine: str) -> str:
    return ACCOUNT.get(engine, engine)


# ---- the reset a notice names --------------------------------------------------------------------------------------

def notice(text: str | None) -> str:
    """'' when the text is no usage-limit notice of an agent CLI; else when it says the limit resets ('4:30am
    (Europe/Berlin)'), or 'unknown time'. Only a short text counts."""
    text = " ".join((text or "").split())
    if not text or len(text) > MAX_NOTICE or not NOTICE.search(text):
        return ""
    when = RESETS.search(text)
    return (when.group("when").strip(" .·∙,;") if when else "") or "unknown time"


def until(when: str | None, now: float | None = None, engine: str = "", known_reset: KnownReset | None = None) -> str:
    """When to try again, as a stamp: the notice's time of day on this PC's clock plus a small margin; RETRY_SECS from
    now when it names no time, or one that has passed. When the notice gives no usable time (a time of day that has
    passed, a date with no time, no time at all) while the engine's account is known out until later (known_reset): that
    reset plus the margin, never a guess sooner than what is known (18 Dec: 'resets 11am' read at 13:48 retried every
    30 minutes until the next morning; 19 Dec, scratch board: the decision engine's 'Dec 22' cut codex's known 3-day
    reset down to 30 minutes in mark_out)."""
    now = time.time() if now is None else now
    at = reset_at(when, now)
    if not at and engine and known_reset is not None:
        back = known_reset(engine)
        if back:
            at = secs(back)
    return stamp(at + MARGIN_SECS if at else now + RETRY_SECS)


def reset_at(when: str | None, now: float) -> float:
    """The reset the notice names, in seconds since the epoch; 0 when it names none, or one that has passed."""
    at = exact(when or "", now)
    m = None if at else CLOCK.search(when or "") or CLOCK24.search(when or "")
    if m:
        hour, minute, ap = int(m.group("h")), int(m.group("m") or 0), (m.groupdict().get("ap") or "").lower()
        if not ap or 1 <= hour <= 12:
            hour = hour % 12 + (12 if ap == "pm" else 0) if ap else hour
            day, date = time.localtime(now), DATE.search(when or "")
            if date:                                 # "Dec 10th, 2026 10:40 AM": the day is named
                month = MONTHS.index(date.group("mon").lower()[:3]) + 1
                year = int(date.group("year") or day.tm_year)
                at = time.mktime((year, month, int(date.group("day")), hour, minute, 0, 0, 0, -1))
                at = at if at > now else 0.0
            else:
                at = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, hour, minute, 0, 0, 0, -1))
                if 0 <= now - at <= JUST_SECS:
                    at = now                         # it has only just passed: the limit is over, or will be in a moment
                elif at <= now:
                    at = at + 86400 if at + 86400 - now <= NEAR_SECS else 0.0
    return at


def exact(when: str, now: float) -> float:
    """The reset in seconds since the epoch when the notice names it exactly: a full date and time
    ("2026-12-18T22:34:56Z": UTC, or the offset it names; with neither, this PC's clock), or a span from now ("in 6
    days, 23 hours", "3h"). 0 when it names neither, or a time that has passed."""
    iso = ISO.search(when)
    if iso:
        y, mo, d = (int(x) for x in iso.group("d").split("-"))
        h, mi = (int(x) for x in iso.group("t").split(":"))
        z = iso.group("z") or ""
        if z:
            off = 0 if z == "Z" else (1 if z[0] == "+" else -1) * (int(z[1:3]) * 3600 + int(z[-2:]) * 60)
            at = float(calendar.timegm((y, mo, d, h, mi, 0, 0, 0, 0)) - off)
        else:
            at = time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))
        return float(at) if at > now else 0.0
    if CLOCK.search(when) or CLOCK24.search(when) or DATE.search(when):
        return 0.0                                   # a time of day: until() reads it as one
    total = sum(int(m.group("n")) * SPAN_SECS[m.group("u")[0].lower()] for m in SPAN.finditer(when))
    return now + total if total else 0.0


# ---- detection -----------------------------------------------------------------------------------------------------

def _match_notice(engine: str, kind: str, text: str, known_reset: KnownReset | None = None) -> dict[str, Any]:
    rel = IN_MINUTES.search(text)
    if rel and (rel.group("h") or rel.group("m")):
        wait = int(rel.group("h") or 0) * 3600 + int(rel.group("m") or 0) * 60
        return {"engine": engine, "kind": kind, "when": rel.group(0).strip(), "until": stamp(time.time() + wait)}
    when = notice(text) if kind == "limit" else ""
    when = "" if when == "unknown time" else when
    return {"engine": engine, "kind": kind, "when": when,
            "until": until(when, engine=engine, known_reset=known_reset) if when else ""}


def classify_trailing(engine: str, text: str | None, *, known_reset: KnownReset | None = None) -> dict[str, Any]:
    """Detect engine-specific quota/limit banners appended to the tail of a turn (even when len(text) > MAX_TEXT or
    the runner closed with is_error=False). Only the final tail is inspected so ordinary prose never matches."""
    raw = (text or "").replace("\r\n", "\n").rstrip()
    if not raw:
        return {}
    tail = raw[-MAX_TEXT:]
    for kind, sig in TRAILING_SIGNATURES.get(engine, []):
        m = sig.search(tail)
        if m:
            matched = " ".join(m.group(0).split())
            return _match_notice(engine, kind, matched, known_reset)
    return {}


def vm_limit_kind(text: str | None) -> str:
    """daily_compute, concurrent_env or "": which of Antigravity's cloud VM limits the text is (token quota is "")."""
    if not text:
        return ""
    s = str(text)
    if wording.AGY_VM_CONCURRENT.search(s):
        return VM_CONCURRENT
    if not any(p.search(s) for p in wording.AGY_VM_DAILY):
        return ""
    return "" if wording.AGY_VM_TOKEN_WORDS.search(s) and not wording.AGY_VM_STRONG.search(s) else VM_DAILY


def next_pacific_midnight(now: float | None = None) -> float:
    """Epoch seconds of the next 00:00 America/Los_Angeles (US clocks change at 02:00, so midnight exists once a day)."""
    import datetime as dt
    try:
        from zoneinfo import ZoneInfo
        tz: dt.tzinfo = ZoneInfo(PACIFIC)
    except Exception:                       # no tz database: standard time, never a wrong DST guess later
        tz = dt.timezone(dt.timedelta(hours=-8), "PST")
    local = dt.datetime.fromtimestamp(time.time() if now is None else now, tz)
    return dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(0), tzinfo=tz).timestamp()


def vm_signal(engine: str, text: str | None, now: float | None = None) -> dict[str, Any]:
    """An Antigravity cloud VM limit as a thread-scoped signal, or {}. The VM lane's limit is not the account's: the
    cloud thread moves on (overflow), and the antigravity account, with its token quota and local runs, stays in."""
    if account(engine) != ANTIGRAVITY:
        return {}
    collapsed = " ".join((text or "").split())
    kind = vm_limit_kind(collapsed) if len(collapsed) <= VM_MAX_TEXT else ""
    if not kind:
        return {}
    t = time.time() if now is None else now
    at = next_pacific_midnight(t) if kind == VM_DAILY else t + VM_CONCURRENT_SECS
    return {"engine": engine, "kind": "capacity", "when": "", "until": stamp(at), "scope": VM_SCOPE, "vmLimit": kind}


def classify(engine: str, text: str | None, *, known_reset: KnownReset | None = None) -> dict[str, Any]:
    """{} when text is no account notice of this engine; else {"engine", "kind", "when", "until"}: kind one of
    limit, quota, auth, model, capacity, when the reset as the notice says it ('' when it names none), until when to
    try this engine again (known_reset: what the host knows of the account's reset, see until)."""
    vm = vm_signal(engine, text)
    if vm:
        return vm
    trailing = classify_trailing(engine, text, known_reset=known_reset)
    if trailing:
        return trailing
    collapsed = " ".join((text or "").split())
    collapsed = re.sub(r"^the run ended with an error:\s*", "", collapsed)        # how the Pi runner reports a model error
    if not collapsed or len(collapsed) > MAX_TEXT:
        return {}
    for kind, sig in SIGNATURES.get(engine, []):
        if sig.search(collapsed):
            found = _match_notice(engine, kind, collapsed, known_reset)
            named = wording.CLAUDE_MODEL.search(collapsed) if kind == "model" and account(engine) == CLAUDE else None
            return {**found, "model": named.group(0)} if named else found
    return {}


def log_errors(log: str | None) -> list[str]:
    """The CLI's own error messages at the end of a run's log ({"type": "error"} and turn.failed lines), last first.
    A message that is itself JSON (Codex passes the API's error on) gives its inner message too."""
    if not log:
        return []
    try:
        with open(log, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 16000))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    out: list[str] = []
    for line in tail.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        m = ev.get("message") if ev.get("type") == "error" else \
            (ev.get("error") or {}).get("message") if ev.get("type") == "turn.failed" and isinstance(ev.get("error"), dict) else None
        if isinstance(m, str) and m:
            out.append(m)
            try:
                inner = json.loads(m)
                im = ((inner.get("error") or {}) if isinstance(inner, dict) else {}).get("message")
                if isinstance(im, str) and im:
                    out.append(im)
            except ValueError:
                pass
    return list(reversed(out))


def from_log(engine: str, log: str | None, *, known_reset: KnownReset | None = None) -> dict[str, Any]:
    """The first account notice among the log's own error events, or {}."""
    for m in log_errors(log):
        s = classify(engine, m, known_reset=known_reset)
        if s:
            return s
    return {}


def session_lost(text: str | None) -> dict[str, Any]:
    """{"kind": "session"} when a run ended because its conversation or remote session is gone, else {}."""
    collapsed = " ".join((text or "").split())
    return {"kind": SESSION, "when": "", "until": ""} if collapsed and SESSION_LOST.search(collapsed[-4000:]) else {}
