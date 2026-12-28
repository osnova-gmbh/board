"""Yellow/Red: each subscription's real usage and reset, read where the provider says it, and what the board does with
it (docs/research/quota-telemetry-throttling.md, section 7, phases 1, 3 and 4).

  see(engine, ev)          a line of a run's stream: Claude's rate_limit_event (utilization 0..1, resetsAt, status,
                           unifiedWindows), Codex's token_count (rate_limits.primary/secondary used_percent) and its
                           app-server account/rateLimits/updated (usedPercent, windowDurationMins, resetsAt) are kept
                           per account and window in store.state["quota"]
  codex_session(path)      the last token_count of a Codex session file (~/.codex/sessions), after a codex exec run
  level(engine)            "green", "yellow" (about 80 % of a window used, or Claude's allowed_warning) or "red"
                           (about 95 %, or rejected). A window whose reset has passed counts no more
  route(engine, kind)      the engine a NEW thread or review goes to: the given one unless it is Yellow or Red and an
                           engine of the owner's order for that kind is greener; never "none" (total work never slows:
                           when every engine is Yellow, the work still starts). With expiring-quota preference enabled,
                           eligible Green subscriptions with spare allowance are ordered by their next reset.
  prefer(candidates)       the same for a list of review candidates: the greenest ones, in their order
  red_handover(tid, t)     at a turn boundary (the run just answered) a thread on a Red engine moves to the next engine
                           of the owner's order that is not Red: work in progress committed on its branch, a
                           hand-over note for its next message (continuity.wip_commit, continuity.handover_note)
  reserved(engine)         the protected supervisor engine (supervisor_engine, else the engine the orchestrator runs on)
                           reached supervisor_reserve_pct: route, prefer and red_handover keep new work and reviews off
                           it (orch and decider routing never), unless its spare allowance is about to reset unused
                           (burnSoon) or, with supervisor_allow_work_fallback, no other build engine is below Red
  hold_for_reset(tid, msg) with pool_cycling, a work run whose build pool (the work order) is all Red or out does not
                           start: the thread is parked on "quota-reset" with the pool's soonest reset, nobody is asked
  wake_parked_work()       every round and after each probe: once a build engine is back below Red, the parked threads
                           move to the best engine of the work order and start; ORCH hears one line

Settings (board-settings.json "continuity"): "yellow": 80, "red": 95 (percent of a window), "quota": false turns all of
this off; "supervisor_reserve_pct": 0 (off; e.g. 70), "supervisor_engine": "" (the orchestrator's engine),
"supervisor_allow_work_fallback": false, "pool_cycling": false. Only with continuity enabled does anything move; the
readings are kept either way (GET /api/quota)."""
import datetime
import json
import math
import os
import subprocess
import tempfile
import threading
import urllib.request
import re
import time
import uuid
from collections.abc import Iterator
from typing import Any

from . import agents, cloud, config, continuity, engines, ownbranches, reset_schedule, store
from .shapes import Thread

YELLOW, RED = 80.0, 95.0
MARGIN_SECS = 90                      # a window counts this long past its reset, then it is gone
HOLD_SECS = 81 * 60                   # a stale reading without a reported reset keeps its level this long: the longest
                                      # calm probe interval plus the waits of three failed refreshes
LEVELS = ("green", "yellow", "red")


def _num(v: Any) -> float | None:
    try:
        n = float(v) if v is not None and v != "" else None
        return n if n is not None and math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def _epoch(v: Any) -> float:
    """A reset as Unix seconds: epoch seconds (or milliseconds), or an ISO stamp; 0 when none."""
    n = _num(v)
    if n is not None:
        return n / 1000 if n > 1e12 else n
    if isinstance(v, str):
        try:
            dt = datetime.datetime.fromisoformat(v)
            return dt.timestamp() if dt.tzinfo else 0.0
        except (ValueError, OverflowError, OSError):
            pass
    return 0.0


def thresholds() -> tuple[float, float]:
    s = continuity.settings()
    y, r = _num(s.get("yellow")), _num(s.get("red"))
    y = y if y is not None and 0 < y <= 100 else YELLOW
    r = r if r is not None and y < r <= 100 else max(RED, y)
    return y, r


def on() -> bool:
    """Whether the controller moves work: continuity is on and "quota" isn't set to false."""
    return continuity.enabled() and continuity.settings().get("quota", True) is not False


# ---- reading ---------------------------------------------------------------------------------------------------------

def _claude(ev: dict[str, Any]) -> list[dict[str, Any]]:
    info = ev.get("rate_limit_info") or ev.get("rateLimitInfo") or {}
    if not isinstance(info, dict):
        return []
    out: list[dict[str, Any]] = []
    status = str(info.get("status") or "")
    wins = info.get("unifiedWindows") or info.get("unified_windows") or {}
    if isinstance(wins, dict):
        for name, w in wins.items():
            if isinstance(w, dict) and _num(w.get("utilization")) is not None:
                out.append({"window": str(name), "used": _num(w.get("utilization")) * 100,  # type: ignore[operator]
                            "resets": _epoch(w.get("resetsAt") or w.get("resets_at"))})
    name = str(info.get("rateLimitType") or info.get("rate_limit_type") or "")
    util = _num(info.get("utilization"))
    resets = _epoch(info.get("resetsAt") or info.get("resets_at"))
    if util is not None or status in ("allowed_warning", "rejected"):
        win = name or "unified"
        out = [w for w in out if w["window"] != win]
        out.append({"window": win, "used": (util * 100) if util is not None else None, "resets": resets, "status": status})
    return out


def _codex_windows(rl: Any, camel: bool) -> list[dict[str, Any]]:
    if not isinstance(rl, dict):
        return []
    out: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        w = rl.get(slot)
        if not isinstance(w, dict):
            continue
        used = _num(w.get("usedPercent" if camel else "used_percent"))
        if used is None:
            continue
        mins = _num(w.get("windowDurationMins" if camel else "window_minutes"))
        resets = _epoch(w.get("resetsAt" if camel else "resets_at"))
        if not resets and _num(w.get("resets_in_seconds")) is not None:
            resets = time.time() + float(w["resets_in_seconds"])
        out.append({"window": f"{int(mins)}m" if mins else slot, "used": used, "resets": resets})
    return out


def samples(ev: Any) -> list[dict[str, Any]]:
    """The usage windows a stream line names: [{"window", "used" (percent or None), "resets" (epoch), "status"?}]."""
    if not isinstance(ev, dict):
        return []
    if ev.get("type") == "rate_limit_event":
        return _claude(ev)
    p = ev.get("payload") if ev.get("type") == "event_msg" else ev
    if isinstance(p, dict) and p.get("type") == "token_count":
        return _codex_windows(p.get("rate_limits"), camel=False)
    res = ev.get("result")
    if ev.get("method") == "account/rateLimits/updated" or (isinstance(res, dict) and ("rateLimits" in res or "rateLimitsByLimitId" in res)):
        body = ev.get("params") if ev.get("method") else res
        by_id = body.get("rateLimitsByLimitId") if isinstance(body, dict) else None
        rl = (by_id or {}).get(engines.CODEX) if isinstance(by_id, dict) else None
        return _codex_windows(rl or (body.get("rateLimits") if isinstance(body, dict) else None), camel=True)
    return []


def record(engine: str, got: list[dict[str, Any]], source: str = "") -> None:
    """Keeps the windows read for the engine's account (the newest reading of each window). Under the lock."""
    acc = continuity.account(engine)
    if not acc or not got:
        return
    box = store.state.setdefault("quota", {}).setdefault(acc, {})
    now = store.now()
    for w in got:
        key = str(w["window"])
        prev = box.get(key, {})
        used = _num(w.get("used"))
        if used is not None and not 0 <= used <= 100:
            continue
        reset = _num(w.get("resets"))
        resets = continuity._stamp(reset) if reset and 0 < reset < 253402300800 else ""
        if not resets and acc == engines.CODEX and continuity._secs(prev.get("resets", "")) > time.time():
            resets = prev["resets"]  # sparse app-server notification
        row = dict(w, used=used, resets=resets, status=w.get("status", ""), at=now, source=source,
                   basis=w.get("basis", "subscription_allowance"))
        age = continuity._secs(now) - continuity._secs(prev.get("at", ""))
        old = _num(prev.get("used"))
        if (resets and resets == prev.get("resets") and used is not None and old is not None
                and used >= old and 0 < age <= freshness(acc)):
            rate = (used - old) * 3600 / age
            row["pctPerHour"] = round(rate, 3)
            if rate > 0:
                row["estMinutesToRed"] = round(max(0, thresholds()[1] - used) * 60 / rate, 1)
        box[key] = row


def _active(acc: str) -> bool:
    with store.lock:
        return any(continuity.account(str(t.get("cloudProvider") or t.get("engine"))) == acc
                   and t.get("run") == "running" for t in store.state["threads"].values())


def freshness(acc: str) -> int:
    if acc == engines.CLAUDE:
        return 1800
    return 300 if _active(acc) else 900


def see(engine: str, ev: Any, source: str = "stream") -> int:
    """A line of a run's stream: its usage windows are kept. The number of windows read."""
    try:
        got = samples(ev)
    except Exception:          # a line of a shape nobody expected never breaks the run that wrote it
        return 0
    if got:
        with store.lock:
            record(engine, got, source)
    return len(got)


def codex_session(path: str) -> list[dict[str, Any]]:
    """The windows of the last token_count in a Codex session file; [] when it has none."""
    last: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"token_count"' not in line or "rate_limits" not in line:
                    continue
                try:
                    got = samples(json.loads(line))
                except ValueError:
                    continue
                last = got or last
    except OSError:
        return []
    return last


# ---- judging ---------------------------------------------------------------------------------------------------------

def windows(engine: str, now: float | None = None) -> dict[str, dict[str, Any]]:
    """The account's windows that still count (their reset hasn't passed). Under the lock."""
    now = time.time() if now is None else now
    acc = continuity.account(engine)
    box = _readings(acc)
    max_age = freshness(acc) if box else 0
    live: dict[str, dict[str, Any]] = {}
    for name, w in box.items():
        if not isinstance(w, dict):
            continue
        r = continuity._secs(str(w.get("resets") or ""))
        if r and now >= r + MARGIN_SECS:
            continue                               # the window reset: what it said is over
        age = now - continuity._secs(str(w.get("at", "")))
        stale = age > max_age
        item = dict(w, stale=stale, confidence="stale" if stale else "measured")
        if stale:
            item.pop("pctPerHour", None)
            item.pop("estMinutesToRed", None)
            # Usage cannot fall before a reset: the reading still bounds it until then, or between refreshes.
            item["held"] = bool(r) or age <= HOLD_SECS
        live[str(name)] = item
    return live


def _readings(account: str) -> dict[str, dict[str, Any]]:
    return (store.state.get("quota") or {}).get(account) or {}


def _window_rank(w: dict[str, Any], yellow: float, red: float) -> int:
    used = _num(w.get("used"))
    status = w.get("status")
    if status == "rejected" or (used is not None and used >= red):
        return 2
    return int(status == "allowed_warning" or (used is not None and used >= yellow))


def _level(account: str, current: dict[str, dict[str, Any]], y: float, r: float, *, hold: bool = False) -> str:
    worst = 0
    for w in current.values():
        lv = _window_rank(w, y, r)
        if w.get("stale") and not (hold and w.get("held")):
            lv = min(lv, 1) if account == engines.CLAUDE and w.get("resets") else 0
        worst = max(worst, lv)
    return LEVELS[worst]


def level(engine: str, now: float | None = None, *, hold: bool = False) -> str:
    """green, yellow or red for the engine's account, from its most used window. A Red handover needs a fresh reading
    (without `hold` a stale Claude reading with a reported reset counts as Yellow at most, any other stale reading as
    Green); with `hold` (routing, the quota view) a stale reading of any account keeps its level while held."""
    return _level(continuity.account(engine), windows(engine, now), *thresholds(), hold=hold)


def rank(engine: str, now: float | None = None) -> int:
    lv = LEVELS.index(level(engine, now, hold=True))
    return 3 if continuity.is_out(engine, continuity._stamp(now) if now is not None else None) else lv


def _reset_facts(account: str, now: float, settings: dict[str, Any], current: dict[str, dict[str, Any]],
                 level_: str) -> dict[str, Any]:
    """Reset timing and spare allowance of an account. `fullResetHours` is when the last of its windows resets: the
    latest of the windows' reported resets and the time by which every calendar entry has reset once more (a window
    without a reported reset counts as that time). A calendar entry that no reading covers still counts, so a short
    window read alone never stands in for a weekly one. Spare quota only expires when all of it resets soon, so
    `unusedPct` (the smallest headroom) and `burnSoon` need a fresh measurement of every window that still counts:
    a stale window can neither be skipped nor hide a fuller one."""
    live = reset_schedule.reported_resets(_readings(account))
    reset = reset_schedule.next_expected_reset(account, now, settings=settings, live=live)
    calendar = reset_schedule.last_scheduled(account, now, settings=settings, live=live)
    used: float | None = None
    last, estimated, measured = 0.0, False, True
    for row in current.values():
        value = _num(row.get("used"))
        stamp = _epoch(row.get("resets"))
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
    unused = 100 - used if used is not None and measured else None
    full = (last - now) / 3600 if current and math.isfinite(last) else None
    burn = (account not in continuity.PAID_LAST and level_ == "green" and measured and unused is not None
            and unused >= 25 and full is not None and 0 < full <= reset_schedule.burn_hours(settings))
    return {"nextExpectedReset": reset.stamp, "resetSource": reset.source, "hoursToReset": reset.hours,
            "unusedPct": unused, "fullResetHours": full,
            "fullResetSource": "none" if full is None else "schedule" if estimated else "live", "burnSoon": burn}


def _burn_time(engine: str, now: float, settings: dict[str, Any]) -> float:
    with store.lock:
        facts = _reset_facts(continuity.account(engine), now, settings, windows(engine, now), "green")
    return float(facts["fullResetHours"]) if facts["burnSoon"] else math.inf


# ---- supervisor reserve ----------------------------------------------------------------------------------------------

BUILD_KINDS = ("work", "review")      # the heavy kinds kept off a protected supervisor engine (orch and decider never)


def reserve_pct(settings: dict[str, Any] | None = None) -> float:
    """continuity.supervisor_reserve_pct: the usage (percent of a window) from which the supervisor engine takes no new
    build work. 0 (the default, or anything invalid) turns the reserve off."""
    raw = (continuity.settings() if settings is None else settings).get("supervisor_reserve_pct", 0)
    pct = None if isinstance(raw, bool) else _num(raw)
    return pct if pct is not None and 0 < pct <= 100 else 0.0


def supervisor(settings: dict[str, Any] | None = None) -> str:
    """The protected supervisor engine: continuity.supervisor_engine, else the engine the orchestrator runs on (the
    first of its order, or the board's agents engine); '' while the reserve is off, and when a hand-edited name is no
    engine (the reserve then guards nothing rather than an engine nobody named)."""
    settings = continuity.settings() if settings is None else settings
    if not reserve_pct(settings):
        return ""
    named = settings.get("supervisor_engine")
    if named is None or named == "":
        return str(agents.own_engine("orch") or "")
    return named if isinstance(named, str) and named in agents.ENGINES else ""


def _holds(account: str, w: dict[str, Any], now: float, settings: dict[str, Any]) -> bool:
    """A reading still says what the account has used: it is fresh, or no reset came since it was read (its reported
    reset is still ahead, or the reset calendar shows none since). Usage only drops at a reset."""
    if not w.get("stale"):
        return True
    if _epoch(w.get("resets")):
        return True                           # (windows() drops a window once its reset has passed)
    at = continuity._secs(str(w.get("at") or ""))
    if not at:
        return False
    after = reset_schedule.next_expected_reset(account, at, settings=settings)
    return after.source == "schedule" and now < _epoch(after.stamp)


def used_pct(engine: str, now: float | None = None, settings: dict[str, Any] | None = None) -> float | None:
    """The account's most used window that still holds (_holds). None when nothing is known."""
    now = time.time() if now is None else now
    settings = continuity.settings() if settings is None else settings
    acc = continuity.account(engine)
    with store.lock:
        live = windows(engine, now)
    used = [n for w in live.values() if _holds(acc, w, now, settings) and (n := _num(w.get("used"))) is not None]
    return max(used) if used else None


def reserved(engine: str, now: float | None = None, settings: dict[str, Any] | None = None) -> bool:
    """The engine is the protected supervisor and a window that still holds (_holds) reached the reserve: build work
    goes elsewhere. Never while the controller is off (on()), and not while the account's spare allowance is about to
    reset unused: the account-wide burnSoon of GET /api/quota (_reset_facts), which needs a fresh reading of every
    window that still counts, all of them resetting within burn_before_reset_hours and at least a quarter of the most
    used one unused. Work on a short window also spends the weekly one, so a short window resetting soon never lifts
    a reserve while a weekly window resets later; a stale reading only bounds usage from below and never lifts it."""
    settings = continuity.settings() if settings is None else settings
    sup = supervisor(settings)
    if not sup or continuity.account(engine) != continuity.account(sup) or not on():
        return False
    now = time.time() if now is None else now
    pct = reserve_pct(settings)
    acc = continuity.account(engine)
    with store.lock:
        current = windows(engine, now)
        holding = any(_holds(acc, w, now, settings) and (used := _num(w.get("used"))) is not None and used >= pct
                      for w in current.values())
        if not holding:
            return False
        level_ = _level(acc, current, *thresholds(), hold=True)
        return not _reset_facts(acc, now, settings, current, level_)["burnSoon"]


def work_fallback(settings: dict[str, Any] | None = None) -> bool:
    return (continuity.settings() if settings is None else settings).get("supervisor_allow_work_fallback") is True


def build_rank(engine: str, kind: str = "work", now: float | None = None,
               settings: dict[str, Any] | None = None) -> float:
    """rank() for routing a kind of thread. For work and reviews (never orch): a reserved supervisor engine counts as
    worse than Yellow when it may take them as a last resort (supervisor_allow_work_fallback), else as worse than out
    (3.5: route() never picks it over an engine that is out, which waits for its reset or re-homes instead); and with
    pool_cycling a stale reading that still holds keeps its level (_held_rank)."""
    settings = continuity.settings() if settings is None else settings
    r: float = rank(engine, now)
    if kind not in BUILD_KINDS or r >= 3:
        return r
    now = time.time() if now is None else now
    if r < 2 and pool_cycling(settings):
        r = max(r, float(_held_rank(engine, now, settings)))
    if reserved(engine, now, settings):
        r = max(r, 1.5 if work_fallback(settings) else 3.5)
    return r


def _held_rank(engine: str, now: float, settings: dict[str, Any]) -> int:
    """The level of the account's stale readings that still hold (_holds): a Red account whose last probe aged stays
    Red until its reset, so work neither goes to it nor wakes on an old reading going quiet."""
    acc = continuity.account(engine)
    y, red = thresholds()
    with store.lock:
        return max((_window_rank(w, y, red) for w in windows(engine, now).values()
                    if w.get("stale") and _holds(acc, w, now, settings)), default=0)


def route(engine: str, kind: str = "work", t: Thread | None = None, tid: str = "", *, remote: bool = False) -> str:
    """Keep the greenest eligible engine in the configured order, optionally preferring a Green account about to reset.
    Work and reviews leave a protected supervisor engine once its usage reached the reserve (build_rank), also when
    somebody chose that engine outside the order: the order's engines are its candidates then."""
    if not on() or not engine:
        return engine
    settings = continuity.settings()
    prefer_burn = settings.get("prefer_expiring_quota") is True
    now = time.time()
    mine = build_rank(engine, kind, now, settings)
    if mine == 0 and not prefer_burn:
        return engine
    o = continuity.order(kind)
    if engine in o:
        at = o.index(engine)
        others = o[at + 1:] + o[:at]
    elif kind in BUILD_KINDS and reserved(engine, now, settings):
        others = list(o)
    else:
        return engine
    ro = agents.read_only(t) if t is not None else False
    best, best_rank = engine, mine
    best_burn = _burn_time(engine, now, settings) if prefer_burn and mine == 0 else math.inf
    for e in continuity.paid_last(others):
        if e == engine or continuity.account(e) == continuity.account(engine):
            continue
        if ro and e not in continuity.READ_ONLY_ENGINES:
            continue
        if (not cloud.available(e) if remote else agents.engine_missing(e)) or continuity.over_cap(e, tid):
            continue
        if t is not None and continuity.model_unavailable(e, continuity.model_for(e, t)):
            continue
        r = build_rank(e, kind, now, settings)
        if r < best_rank:
            best, best_rank = e, r
            if r == 0 and not prefer_burn:
                break
        if r == 0 and prefer_burn:
            burn = _burn_time(e, now, settings)
            if burn < best_burn:
                best, best_burn = e, burn
    return best


def prefer(candidates: list[str]) -> list[str]:
    """Review candidates without the Yellow and Red ones while a greener one is among them (their order kept). A
    protected supervisor engine past its reserve is no candidate at all (kept_for_supervision), also when it is the
    only one: [] then. With supervisor_allow_work_fallback it stays one, as a last resort."""
    if not on() or not candidates:
        return candidates
    settings = continuity.settings()
    now = time.time()
    open_ = [e for e in candidates if not kept_for_supervision(e, "review", now, settings)]
    if not open_:
        return []
    ranks = {e: build_rank(e, "review", now, settings) for e in open_}
    least = min(ranks.values())
    return [e for e in open_ if ranks[e] == least]


def kept_for_supervision(engine: str, kind: str = "review", now: float | None = None,
                         settings: dict[str, Any] | None = None) -> bool:
    """Work or a review may not go to the engine at all: it is the protected supervisor past its reserve and
    supervisor_allow_work_fallback does not let it take build work as a last resort."""
    settings = continuity.settings() if settings is None else settings
    return kind in BUILD_KINDS and not work_fallback(settings) and reserved(engine, now, settings)


def _bound_thread(tid: str, t: Any, settings: dict[str, Any] | None = None) -> bool:
    """A work or review thread (never the orchestrator, the decider or a probe) whose next turn would spend the protected
    supervisor past its reserve (reserved: not in its burnSoon window). Under the lock."""
    return (isinstance(t, dict) and tid != "ORCH" and continuity.kind_of(tid, t) in BUILD_KINDS
            and reserved(continuity.engine_of(t), settings=settings))


def _reserve_bound(tid: str, t: Any, msg: dict[str, Any], settings: dict[str, Any] | None = None) -> bool:
    """The reserve decides where this turn runs (_off_reserve), whoever sent it, the user's own words and clicks
    included: a work or review thread's own turn on the protected supervisor past its reserve. Not a review the thread
    asks for (it runs in a thread of its own, on a reviewer the reserve already filters), a compaction (the user's own
    "/compact" of that conversation: no build work) or its cloud session's hand-over push turn (it does no build work
    and is what lets the thread leave without its work left behind). Under the lock."""
    if not isinstance(t, dict) or msg.get("compact") or msg.get("redHandover"):
        return False
    if msg.get("review") and continuity.kind_of(tid, t) != "review":
        return False
    return _bound_thread(tid, t, settings)


def _reviewed(t: Any) -> str:
    """The account a review thread reviews ('' for any other thread): a moved review avoids it while another can."""
    if not isinstance(t, dict) or t.get("kind") != "review":
        return ""
    of = store.state["threads"].get(str(t.get("reviewOf") or ""))
    return continuity.account(continuity.engine_of(of)) if isinstance(of, dict) else ""


def _move_limit(kind: str, settings: dict[str, Any]) -> float:
    """The build_rank below which an engine takes a turn the reserve keeps off the supervisor: Green or Yellow, and Red
    too where route() places new work on Red (pool cycling off, or a review), but not with the fallback, which ranks
    the supervisor above Red. _off_reserve picks by it, and a cloud session's hand-over off the supervisor holds by it
    (_pool_switch_holds)."""
    return 1.5 if work_fallback(settings) else 2.0 if kind == "work" and pool_cycling(settings) else 3.0


def _off_reserve(own: str, pool: dict[str, float], now: float, settings: dict[str, Any], kind: str = "work",
                 avoid: str = "") -> str | None:
    """Where a turn the reserve binds (_reserve_bound) runs: the greenest engine of its pool that may take it, never one
    on the supervisor's account or one that is out: Green or Yellow, and Red too where route() places new work on Red
    (pool cycling off, or a review) but not with the fallback, which ranks the supervisor above Red. A review keeps off
    the reviewed account (`avoid`) while another can take it. Else `own` when supervisor_allow_work_fallback lets the
    supervisor take build work as the last resort; None: no turn starts on it, it waits. Under the lock."""
    fallback = work_fallback(settings)
    limit = _move_limit(kind, settings)
    acc = continuity.account(own)
    usable = {e: r for e, r in pool.items() if continuity.account(e) != acc and r < limit}
    if avoid and any(continuity.account(e) != avoid for e in usable):
        usable = {e: r for e, r in usable.items() if continuity.account(e) != avoid}
    if usable:
        return _best_build(usable, own, now, settings, kind)
    return own if fallback else None


def _keeps_off(tid: str, t: Thread, old: str, new: str,
               available_cloud: frozenset[str] | set[str] | None) -> bool:
    """A woken parked thread's hand-over did not move it: its parked build message still stays off `old`, because old
    takes no build work (Red, out, or kept for supervision without the fallback), or old is the protected supervisor
    past its reserve whose fallback takes build work only while no other engine can, and `new` still can
    (_pool_switch_holds). Under the lock."""
    if build_rank(old, "work") >= 2:
        return True
    return reserved(old) and _pool_switch_holds(tid, t, old, new, available_cloud)


RED_WHY = "usage near its limit (Red)"
RESERVE_WHY = "usage reserve for supervision"     # reads in "<engine> ended at its …" and "wip: … (cut off: …)"
PUSH_REASON = {RED_WHY: "this subscription is close to its usage limit",
               RESERVE_WHY: "this subscription is kept for supervising the board"}
WIP_SUBJECT = "wip: hand-over to {new}"
WIP_PUSH = ("(board: {reason}, so the thread moves to {new} after this turn. "
            "Before anything else, save the work for {new} in exactly one commit and push it: git add -A, then "
            "git commit --allow-empty with the subject line \"" + WIP_SUBJECT + "\" and, as its body, a short hand-over "
            "note for {new} (done, left, next, half-finished), ending with a separate trailer line "
            '"Board-Handover: {token}". Then git push origin '
            "HEAD:{branch}. The board checks that commit on origin before {new} starts; without it the thread stays here. "
            "Do no other work in this turn. Reply with a line WIP-SHA: followed by a space and the full git rev-parse HEAD hash.)")
NOTE_MAX = 2000                       # characters of the session's hand-over note carried into the next engine's note
PUSH_ON_ITS_WAY = ("git fetch origin", "origin does not point", "no commit on origin")   # verify_wip errors a later
                                      # look at origin can still clear (a woken parked thread's push waits for them)
POOL_PUSH_WAIT = 30 * 60              # how long a woken parked thread waits for its session's push to reach origin
POOL_PUSH_TRIES = 3                   # hand-over push turns such a session gets; after a failed one the next waits
                                      # POOL_PUSH_WAIT, then twice that (_push_failed)
PUSH_KEYS = ("pushAsked", "pushTries", "pushRetry", "pushStopped", "pushRefused", "noHandover",
             "keepRow")               # t["parked"]: its session's hand-over (_kept)
PUSH_STUCK_SECS = 120                 # a pool push turn that ended without the hand-over step counts as ended after this


def leave_why(tid: str, t: Thread, engine: str) -> str:
    """Why a thread leaves its engine at a turn boundary: RED_WHY when the engine is Red, RESERVE_WHY when it is the
    protected supervisor past its reserve and the thread is work (a review is read-only and short: it finishes where
    it is); '' when it stays."""
    if level(engine) == "red":
        return RED_WHY
    if continuity.kind_of(tid, t) == "work" and reserved(engine):
        return RESERVE_WHY
    return ""


def _successor(tid: str, t: Thread, old: str, *, cloud_only: bool,
               available_cloud: frozenset[str] | set[str] | None) -> str:
    """The next engine of the owner's order after `old` that is not Red, not out, within its cost cap and able to run
    the thread here (a cloud thread: a subscription cloud provider that is available). A protected supervisor engine
    past its reserve takes work and reviews only as the last one, with supervisor_allow_work_fallback. '' when none is."""
    kind = continuity.kind_of(tid, t)
    o = continuity.order(kind)
    if old not in o:
        return ""
    at = o.index(old)
    settings = continuity.settings()
    now = time.time()
    spare = ""
    for e in _successors(tid, t, old, o, at, kind, now, settings, cloud_only=cloud_only,
                         available_cloud=available_cloud):
        if kind in BUILD_KINDS and reserved(e, now, settings):
            spare = spare or e
            continue
        return e
    return spare if work_fallback(settings) else ""


def spent(engine: str, kind: str = "work", now: float | None = None, settings: dict[str, Any] | None = None) -> bool:
    """The engine takes no new work of the kind for its usage: out or Red (rank), and for work and reviews with
    pool_cycling also while a stale Red reading still holds until its reset (_held_rank). build_rank's Red, without
    the supervisor reserve: the build pool and a hand-over's successor judge an engine alike."""
    settings = continuity.settings() if settings is None else settings
    now = time.time() if now is None else now
    if rank(engine, now) >= 2:
        return True
    return kind in BUILD_KINDS and pool_cycling(settings) and _held_rank(engine, now, settings) >= 2


def _successors(tid: str, t: Thread, old: str, o: list[str], at: int, kind: str, now: float,
                settings: dict[str, Any], *, cloud_only: bool,
                available_cloud: frozenset[str] | set[str] | None) -> Iterator[str]:
    ro = agents.read_only(t)
    for e in continuity.paid_last(o[at + 1:] + o[:at]):
        if continuity.account(e) == continuity.account(old) or spent(e, kind, now, settings):
            continue
        if ro and e not in continuity.READ_ONLY_ENGINES:
            continue
        if continuity.over_cap(e, tid):
            continue
        if cloud_only:
            if e not in cloud.PROVIDERS:
                continue                           # a cloud thread never moves onto paid/metered pi or the PC
            if not ((e in available_cloud) if available_cloud is not None else cloud.available(e)):
                continue
        elif agents.engine_missing(e) or continuity.model_unavailable(e, continuity.model_for(e, t)):
            continue
        yield e


def _session_branch(tid: str, t: Thread) -> str:
    """The branch a cloud session's work is on: a confirmed push or PR head (continuity._cloud_branch), else the newest
    branch the thread's own commands made (a cloud runner reports no exit status, so its pushes are never confirmed)."""
    return continuity._cloud_branch(tid, t) or next(
        (b for b in ownbranches.newest(tid) if not continuity.PROTECTED.match(b)), "")


def _window_facts(old: str) -> tuple[float, str]:
    live = windows(old).values()
    used = max((_num(w.get("used")) or 0.0 for w in live), default=0.0)
    resets = min((str(w.get("resets") or "") for w in live if w.get("resets")), default="")
    return used, resets


def verify_wip(tid: str, t: Thread, answer: str) -> dict[str, Any]:
    """The proof a cloud session's hand-over push landed, read from origin itself (the cloud runner reports no exit
    status, so the session's word is not enough): the branch is fetched in the thread's folder and its tip must be the
    hand-over commit (subject WIP_SUBJECT) with a note in its body. {"sha", "subject", "note", "branch"}, or
    {"error"} when it isn't there. Never under the lock: it runs git against the remote."""
    raw = t.get("redHandover")
    pending: dict[str, Any] = raw if isinstance(raw, dict) else {}
    branch = str(pending.get("branch") or "")
    new = str(pending.get("to") or "")
    cwd = str(t.get("cwd") or "")
    if not branch or not cwd or not new:
        return {"error": "no branch or folder to check the hand-over commit in"}

    def git(*args: str) -> tuple[int, str]:
        try:
            r = subprocess.run(["git", *config.GIT_SAFE, "-C", cwd, *args], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=90)
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, type(e).__name__
        return r.returncode, (r.stdout if r.returncode == 0 else r.stderr).strip()

    token = pending.get("token")
    hashes = re.findall(r"(?m)^WIP-SHA: ([0-9a-f]{40}|[0-9a-f]{64})[ \t]*$", answer)
    if not token or len(hashes) != 1:
        return {"error": "missing or ambiguous hand-over revision", "branch": branch}
    expected = hashes[0]
    ref = f"refs/heads/{branch}"
    rc, out = git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", ref)
    if rc:
        return {"error": f"git fetch origin {branch} failed: {out[:200]}", "branch": branch}
    # FETCH_HEAD is shared by concurrent fetches. Read the immutable object and check this exact remote ref.
    rc, out = git("ls-remote", "--refs", "origin", ref)
    if rc or out != f"{expected}\t{ref}":
        return {"error": "origin does not point to this turn's hand-over revision", "branch": branch}
    rc, out = git("log", "-1", "--format=%H%x00%s%x00%b", expected)
    if rc or out.count("\0") < 2:
        return {"error": f"no commit on origin/{branch}", "branch": branch}
    sha, subject, body = out.split("\0", 2)
    if subject.strip() != WIP_SUBJECT.format(new=new):
        return {"error": f"the tip of origin/{branch} is not the hand-over commit ({subject.strip()[:80]!r})",
                "branch": branch, "sha": sha}
    note, _, trailer = body.strip().rpartition("\n")
    if sha != expected or trailer != f"Board-Handover: {token}":
        return {"error": "hand-over commit belongs to another turn", "branch": branch}
    if not note.strip():
        return {"error": f"the hand-over commit {sha[:12]} on origin/{branch} carries no note", "branch": branch, "sha": sha}
    return {"sha": sha, "subject": subject.strip(), "token": token, "note": note.strip()[:NOTE_MAX], "branch": branch}


def _still_current(tid: str, t: Thread, snapshot: Thread) -> bool:
    keys = ("runId", "run", "cloud", "cloudProvider", "cloudSid", "engine", "cwd", "status", "mode", "hold",
            "held", "adoptedPr", "redHandover", "movedFrom")
    return (store.state["threads"].get(tid) is t and tid not in store.procs
            and all(t.get(k) == snapshot.get(k) for k in keys))


def finish_turn(tid: str, t: Thread, msg: dict[str, Any], run: str, *,
                available_cloud: frozenset[str] | None, wip_proof: dict[str, Any] | None) -> None:
    """Persist the answered turn before allowing a Red transition. Called with store.lock."""
    source = cloud.provider(t) if t.get("cloud") else str(t.get("engine") or engines.CLAUDE)
    if not t.get("redHandover") and (not on() or not leave_why(tid, t, source)):
        return
    snapshot = dict(t)
    saved = False
    store.lock.release()
    try:
        # record_turn may have failed, or the transcript could belong to an earlier turn.
        rows = continuity.transcript(tid, 1)
        if rows and rows[0].get("run") == run and rows[0].get("state") == "answered":
            with continuity.transcript_file(tid).open("r+b") as transcript:
                os.fsync(transcript.fileno())
            for _ in range(2):  # another writer may supersede a snapshot before placement
                store.flush(cache=False)
                with store.lock:
                    if store.is_committed_finished(msg):
                        saved = True
                        break
        if saved and snapshot.get("redHandover"):
            # Git verification and durable writes can outlive a provider availability check.
            available_cloud = cloud.available_providers()
    except Exception:
        saved = False
    finally:
        store.lock.acquire()
    if not _still_current(tid, t, snapshot) or msg.get("state") != "answered":
        return
    if not saved or store.has_save_problem() or not store.is_committed_finished(msg):
        store.log_decision({"thread": tid, "decision": "red-handover-unverified", "from": source,
                            "source": "rule", "reason": "answered turn or transcript not durably saved"})
        return
    red_handover(tid, t, str(msg.get("id") or ""), available_cloud=available_cloud, wip_proof=wip_proof)


def red_handover(tid: str, t: Thread, msg_id: str = "", *,
                 available_cloud: frozenset[str] | set[str] | None = None,
                 wip_proof: dict[str, Any] | None = None) -> str:
    """The run just answered and the thread's engine is Red: before the account hits the wall, the thread moves to
    the next engine of the owner's order that is not Red, with its work in progress kept and a hand-over note for its
    next message. Returns the new engine ('' when it stays). Under the lock; callers pass pre-probed
    `available_cloud` for cloud threads.

    Local thread: the work in progress is committed on its own branch (continuity.wip_commit) and the thread moves now.
    Cloud thread (section 7, phase 4: one guarded hand-over push turn): its work lives in the remote session, so the
    board first asks that same session, in one turn, to commit and push it (WIP_PUSH, first in line); when that turn
    ends the session is left and the next message starts a fresh session on the successor provider, on the pushed
    branch. The thread keeps its one slot all along: nothing waits and no run is added."""
    pending = t.get("redHandover")
    if isinstance(pending, dict) and t.get("cloud"):
        if pending.get("msg") == msg_id or not any(
                m.get("id") == pending.get("msg") and m.get("state") in ("queued", "running", "steering")
                for m in store.state["messages"]):
            return _cloud_switch(tid, t, pending, msg_id, wip_proof or {}, available_cloud)
        return ""
    if not on() or agents.read_only(t) or t.get("hold") or t.get("held") or t.get("adoptedPr") or t.get("status") == "done":
        return ""
    from_cloud = bool(t.get("cloud"))
    old = cloud.provider(t) if from_cloud else str(t.get("engine") or engines.CLAUDE)
    why = leave_why(tid, t, old)
    if not why:
        return ""
    new = _successor(tid, t, old, cloud_only=from_cloud, available_cloud=available_cloud)
    if not new:
        return ""
    used, resets = _window_facts(old)
    if from_cloud:
        _queue_push(tid, t, old, new, why, msg_id)
        return ""
    snapshot = dict(t)
    store.lock.release()
    try:
        wip = continuity.red_wip(tid, snapshot, why)
    finally:
        store.lock.acquire()
    if not _still_current(tid, t, snapshot):
        return ""
    if wip is None:
        store.log_decision({"thread": tid, "decision": "red-handover-unverified", "from": old, "to": new,
                            "source": "rule", "reason": "local work could not be saved, keeping the current session"})
        return ""
    t.pop(continuity.SIDS.get(new, ""), None)
    continuity.keep_named(t)
    t["engine"], t["model"] = new, ("" if new == continuity.CODEX_NAME else continuity.model_for(new, t))
    t["handoverNote"] = continuity.handover_note(tid, t, old, new, why, wip)
    moved = {"from": old, "to": new, "why": why, "kind": "red" if why == RED_WHY else "reserve", "until": resets,
             "at": store.now(),
             "msg": msg_id, **({"wip": wip} if wip else {})}
    t.setdefault("failovers", []).append(moved)
    t["movedFrom"] = moved
    t["now"] = continuity.row_note(t)
    store.log_decision({"thread": tid, "decision": "red-handover", "from": old, "to": new, "source": "rule",
                        "used": round(used, 1), "resets": resets, **({"wip": wip} if wip else {}),
                        "why": why,
                        "reason": f"{old} is at {used:.0f}% of a usage window ({why}); {new} takes the thread at "
                                  "this turn boundary, " + ("before the account hits its limit" if why == RED_WHY
                                                            else "keeping the supervisor's reserve")})
    return new


def _queue_push(tid: str, t: Thread, old: str, new: str, why: str, msg_id: str, *,
                pool: bool = False) -> dict[str, Any] | None:
    """The cloud session's one hand-over push turn (WIP_PUSH), first in line: it commits and pushes the session's work
    for `new`, and t["redHandover"] names where the thread goes once origin holds that commit (_cloud_switch). `pool`:
    a parked thread woken onto another provider (_wake), not a turn boundary. None when the policy would refuse one of
    its git commands (nothing queued). Under the lock."""
    used, resets = _window_facts(old)
    branch = _session_branch(tid, t) or f"wip/{tid.lower()}-handover"   # always one the board can check
    from . import policy
    commands = ("git add -A", "git commit --allow-empty -m wip", f"git push origin HEAD:{branch}")
    if any(policy.command_verdict(cmd, t.get("cwd", ""), own_branches=ownbranches.of(tid)).action
           not in ("allow", "none", "pass") for cmd in commands):
        return None
    token = uuid.uuid4().hex
    push = {"id": uuid.uuid4().hex[:10], "thread": tid, "at": store.now(), "state": "queued", "now": True,
            "principal": "board", "redHandover": True,
            "text": WIP_PUSH.format(new=new, branch=branch, token=token, reason=PUSH_REASON[why])}
    store.state["messages"].append(push)
    t["redHandover"] = {"token": token, "from": old, "to": new, "msg": push["id"], "at": store.now(), "after": msg_id,
                        "why": why, "used": round(used, 1), "resets": resets, **({"branch": branch} if branch else {}),
                        **({"pool": True} if pool else {})}
    t["now"] = (f"{old} near its limit" if why == RED_WHY else f"{old} kept for supervision") + \
        f": its session pushes its work, then {new} takes over"
    store.log_decision({"thread": tid, "decision": "red-handover-push", "from": old, "to": new, "source": "rule",
                        "used": round(used, 1), "resets": resets, "cloud": True, "msg": push["id"],
                        **({"branch": branch} if branch else {}), "why": why, **({"pool": True} if pool else {}),
                        "reason": f"{old} is at {used:.0f}% of a usage window ({why}): its cloud session commits "
                                  f"and pushes its work in one turn, then {new} takes the thread"})
    return push


def _pool_switch_holds(tid: str, t: Thread, old: str, new: str,
                       available_cloud: frozenset[str] | set[str] | None) -> bool:
    """A woken parked thread's hand-over still goes where its wake chose: `new` is an available subscription cloud
    provider within its cost cap that takes build work, and it is greener than `old` for build work (old did not
    come back meanwhile). Off the supervisor past its reserve, `new` takes the turn by the rule that chose it
    (_move_limit: a Red provider too while pool cycling is off). Under the lock."""
    if new not in cloud.PROVIDERS or continuity.over_cap(new, tid):
        return False
    if not ((new in available_cloud) if available_cloud is not None else cloud.available(new)):
        return False
    settings = continuity.settings()
    now = time.time()
    to = build_rank(new, "work", now, settings)
    limit = _move_limit(continuity.kind_of(tid, t), settings) if reserved(old, now, settings) else 2.0
    return to < limit and to < build_rank(old, "work", now, settings)


def _cloud_switch(tid: str, t: Thread, pending: dict[str, Any], msg_id: str, proof: dict[str, Any],
                  available_cloud: frozenset[str] | set[str] | None) -> str:
    """The hand-over push turn ended: when origin holds the hand-over commit (verify_wip's proof), the thread leaves
    its cloud session for the successor provider, on that branch, and the successor's note quotes the commit and the
    session's own note. Without the proof the thread stays on its session: nothing it did is left behind. Under the
    lock.

    A woken parked thread's hand-over (pending["pool"]) keeps its parked message held until origin holds the commit:
    while the push may still arrive (origin not there yet, or a fetch failed) it waits, and every round's wake checks
    origin again (_confirm_handovers); it moves once that proof is there. After POOL_PUSH_WAIT, or when the session's
    answer can never prove a push, the thread stays on its session, and its parked message stays parked while that
    provider takes no build work (Red, or kept for supervision without supervisor_allow_work_fallback), parked again
    when something took its park off meanwhile (_held_back): the wake asks the session for another push later
    (_push_failed). Only a provider that takes build work again, or the reserve's fallback once no other provider can
    take the work (_keeps_off), runs the parked message there."""
    t.pop("redHandover", None)
    pool = bool(pending.get("pool"))
    old, new = str(pending.get("from") or cloud.provider(t)), str(pending.get("to") or "")
    if not new or new == old or new not in cloud.PROVIDERS:
        if pool:
            _unpark(t)
        return ""
    if pool and pending.get("stale"):         # a user's turn ran on the session after the push (_mark_stale)
        park = (_held_back(tid, t, pending)
                if _keeps_off(tid, t, old, new, available_cloud) and t.get("status") != "done" else {})
        if park:                              # (no try counted: the wake asks for a new push when one is due)
            _park_says(t, park, f"its {old} session's next hand-over push, then {new}",
                       f"a turn of the user's ran on the {old} session after its hand-over push, so that push misses "
                       f"its work; {old} takes no build work now, so its build work stays off it",
                       str(park.get("pushRetry") or ""))
        else:
            _unpark(t)
        store.log_decision({"thread": tid, "decision": "red-handover-cancelled", "from": old, "to": new,
                            "source": "rule", "cloud": True, "parked": bool(park),
                            "reason": "a turn of the user's ran on the session after its hand-over push: that push "
                                      "misses its work, so it moves nothing"
                                      + ("; the parked message stays parked and the session is asked for a new push"
                                         if park else "")})
        return ""
    if (not proof.get("sha") or proof.get("error") or not pending.get("token")
            or proof.get("token") != pending["token"] or pending.get("msg") != msg_id):
        error = str(proof.get("error") or "")
        since = str(pending.get("awaitingSince") or store.now())       # (the wait counts from the push turn's end)
        if pool and (not error or error.startswith(PUSH_ON_ITS_WAY)) and \
                time.time() - continuity._secs(since) < POOL_PUSH_WAIT:
            if not pending.get("awaiting"):
                store.log_decision({"thread": tid, "decision": "red-handover-waiting", "from": old, "to": new,
                                    "source": "rule", "cloud": True, "branch": str(pending.get("branch") or ""),
                                    "reason": (error or "no proof of the hand-over commit yet")
                                              + f"; the parked message waits until origin holds it, then runs on {new}"})
            t["redHandover"] = {**pending, "awaiting": True, "awaitingSince": since, "checked": store.now()}
            t["now"] = f"{old} hand-over: waiting for its pushed work to reach origin, then {new} takes over"
            return ""
        if pool and _keeps_off(tid, t, old, new, available_cloud) and _held_back(tid, t, pending):
            _push_failed(tid, t, old, new, error or "no proof of the hand-over commit")
            return ""                         # (its build work stays off the spent provider; the session is kept)
        if pool:
            _unpark(t)                        # (its provider takes build work again: the parked message goes on there)
        t["now"] = f"{old} hand-over: its hand-over commit is not on origin, so it stays on its session"
        store.log_decision({"thread": tid, "decision": "red-handover-unverified", "from": old, "to": new,
                            "source": "rule", "cloud": True, "branch": str(pending.get("branch") or ""),
                            "reason": (error or "no proof of the hand-over commit")
                                      + f"; the thread stays on its {old} session instead of leaving work behind"})
        return ""
    # The verified commit names a specific destination. Never redirect it to a different one.
    if (not on() or agents.read_only(t) or t.get("hold") or t.get("held") or t.get("adoptedPr")
            or t.get("status") == "done" or cloud.provider(t) != old
            or (not _pool_switch_holds(tid, t, old, new, available_cloud) if pool else
                (not leave_why(tid, t, old)
                 or _successor(tid, t, old, cloud_only=True, available_cloud=available_cloud) != new))):
        keep_off = pool and _keeps_off(tid, t, old, new, available_cloud)
        if pool and not keep_off:
            _unpark(t)                        # (its provider takes build work again: the parked message runs there)
        t["now"] = f"Hand-over to {new} no longer eligible, staying on {old}"
        reason = t["now"]
        if keep_off and t.get("status") != "done" and _held_back(tid, t, pending):
            if t.get("hold") or t.get("held"):    # (the hold stopped it, not the push: no try counted)
                reason += "; it stays parked, and the hand-over is asked again once the hold ends"
            else:                             # it stays parked: a try counted, so a reason that holds asks no push
                reason += "; it waits for " + _next_try(tid, t, old, new, "the hand-over was no longer eligible")
        store.log_decision({"thread": tid, "decision": "red-handover-cancelled", "from": old, "to": new,
                            "source": "rule", "cloud": True, "reason": reason, "sha": proof["sha"]})
        return ""
    if pool:                                  # its parked message starts on the new provider, once, past the pool
        _unpark(t)
        nxt = next((m for m in store.state["messages"] if m.get("id") == pending.get("after")
                    and m.get("thread") == tid and m.get("state") == "queued"), None)
        if nxt is not None:
            nxt["quotaPass"] = True
    why = leave_why(tid, t, old) or str(pending.get("why") or RED_WHY)
    branch = str(proof.get("branch") or pending.get("branch") or "")
    continuity.keep_named(t)
    for k in cloud.KEYS:
        t.pop(k, None)
    t.update(cloud=True, cloudProvider=new)
    t.pop(continuity.SIDS.get(new, ""), None)
    t["model"] = continuity._cloud_default_model(tid, t, new)
    t["run"] = "idle"
    wip = str(proof["sha"])
    t["handoverNote"] = (continuity.handover_note(tid, t, old, new, why, wip, branch, from_cloud=True, to_cloud=True)
                         + f"\n(board: checked on origin before you started: {branch} is at {wip[:12]}, the hand-over "
                           f"commit \"{proof.get('subject')}\". The {old} session's own hand-over note:\n"
                         + str(proof.get("note") or "") + "\n)")
    moved = {"from": old, "to": new, "why": why, "kind": "red" if why == RED_WHY else "reserve",
             "until": str(pending.get("resets") or ""),
             "at": store.now(), "msg": msg_id, "cloud": True, **({"branch": branch} if branch else {}),
             **({"wip": wip} if wip else {})}
    t.setdefault("failovers", []).append(moved)
    t["movedFrom"] = moved
    t["now"] = continuity.row_note(t)
    store.log_decision({"thread": tid, "decision": "red-handover", "from": old, "to": new, "source": "rule",
                        "cloud": True, "used": pending.get("used"), "resets": pending.get("resets"), "why": why,
                        **({"branch": branch} if branch else {}), **({"wip": wip} if wip else {}),
                        "reason": f"origin/{branch} holds {old}'s hand-over commit {wip[:12]} with its note"
                                  + f"; {new} takes the thread in a fresh session at this turn boundary"})
    return new


# ---- build-pool cycling: park when every build subscription is spent, wake on the first reset ------------------------

QUOTA_RESET = "quota-reset"           # t["parked"]["on"] and t["limit"]["rest"] of a work thread waiting for a reset
RECHECK_SECS = 45 * 60                # no reset known: the parked message is tried again this often all the same
_wake_lock = threading.Lock()         # one wake at a time (the watch, quota.tick and comeback.tick may meet)
_local_seen: frozenset[str] | None = None    # the work-order engines this PC could start at the last check


def pool_cycling(settings: dict[str, Any] | None = None) -> bool:
    """continuity.pool_cycling: work waits for a reset while every build subscription is Red or out (off by default)."""
    return on() and (continuity.settings() if settings is None else settings).get("pool_cycling") is True


def local_ready(t: Thread | None = None, kind: str = "work") -> frozenset[str]:
    """The engines of the work order (a review thread: of the review order) this PC can start: their program is found
    and, for a thread, its account offers the thread's model. Program checks may start a process: call it outside
    store.lock (pass a snapshot of the thread). GET /api/quota reuses the last answer for the work order."""
    global _local_seen
    present = frozenset(e for e in continuity.order(kind) if not agents.engine_missing(e))
    if kind == "work":
        _local_seen = present
    if t is None:
        return present
    return frozenset(e for e in present if not continuity.model_unavailable(e, continuity.model_for(e, t)))


def build_pool(t: Thread | None = None, tid: str = "", *, cloud_only: bool = False,
               available_cloud: frozenset[str] | set[str] | None = None,
               ready_local: frozenset[str] | set[str] | None = None, now: float | None = None,
               settings: dict[str, Any] | None = None, check_caps: bool = True,
               kind: str = "work") -> dict[str, float]:
    """The engines of the owner's work order (`kind` "review": its review order) that could take build work here, with
    their build_rank (0 Green, 1 Yellow, 2 Red, 3 out; a reserved supervisor 3.5, or 1.5 with the fallback). A cloud
    thread counts only available subscription cloud providers (`available_cloud`, probed outside the lock), a local one
    the engines this PC can start (`ready_local` from local_ready; without it the last known answer, or every engine
    before the first check). Runs no program."""
    settings = continuity.settings() if settings is None else settings
    now = time.time() if now is None else now
    ro = agents.read_only(t) if t is not None else False
    local = ready_local if ready_local is not None else _local_seen
    pool: dict[str, float] = {}
    for e in continuity.order(kind):
        if ro and e not in continuity.READ_ONLY_ENGINES:
            continue
        if check_caps and continuity.over_cap(e, tid):
            continue
        if cloud_only:
            if e not in cloud.PROVIDERS or not ((e in available_cloud) if available_cloud is not None else cloud.available(e)):
                continue
        elif local is not None and e not in local:
            continue
        pool[e] = build_rank(e, kind, now, settings)
    return pool


def exhausted(pool: dict[str, float]) -> bool:
    """Every engine of the pool is Red or out (a reserved supervisor without the work fallback counts as Red). An empty
    pool is never exhausted: with no build engine at all the board does what it did before."""
    return bool(pool) and min(pool.values()) >= 2


def _rank_word(r: float) -> str:
    return "reserved for the supervisor" if r != int(r) else "out" if r >= 3 else LEVELS[int(r)]


def _build_return(engine: str, now: float, settings: dict[str, Any]) -> tuple[float, str]:
    """When the engine takes build work again, as (epoch, source): its outage's recorded end ("out"), the reported reset
    of every window that holds it at Red or at the supervisor reserve ("live"), else the reset calendar's estimate
    ("schedule"; the reported resets of windows that hold nothing back never stand in for it). (0, "") when nobody
    knows. Under the lock."""
    back = continuity._secs(continuity.back_at(engine, continuity._stamp(now)))
    if back:
        return back, "out"
    acc = continuity.account(engine)
    y, r = thresholds()
    pct = reserve_pct(settings) if reserved(engine, now, settings) else 0.0
    stamps: list[float] = []
    for w in windows(engine, now).values():
        if not _holds(acc, w, now, settings):
            continue
        used = _num(w.get("used"))
        if _window_rank(w, y, r) >= 2 or (pct and used is not None and used >= pct):
            stamps.append(continuity._secs(str(w.get("resets") or "")))
    if stamps and all(stamps):
        return max(stamps), "live"
    past = {n: s for n, s in reset_schedule.reported_resets(_readings(acc)).items() if s <= now}   # anchors only
    reset = reset_schedule.next_expected_reset(acc, now, settings=settings, live=past)
    stamp = _epoch(reset.stamp) if reset.stamp else 0.0
    return (stamp, "schedule") if stamp else (0.0, "")


def next_build_reset(pool: dict[str, float], now: float | None = None,
                     settings: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The soonest return among the pool's engines that can't take build work now (Red, out or reserved):
    {"engine", "at", "source", "hoursToReset"}, or None when none is blocked or no return is known."""
    settings = continuity.settings() if settings is None else settings
    now = time.time() if now is None else now
    best: tuple[float, str, str] | None = None
    with store.lock:
        for e, r in pool.items():
            if r < 2:
                continue
            at, source = _build_return(e, now, settings)
            if at > now and (best is None or at < best[0]):
                best = (at, e, source)
    if best is None:
        return None
    return {"engine": best[1], "at": continuity._stamp(best[0]), "source": best[2],
            "hoursToReset": round((best[0] - now) / 3600, 2)}


def _when(stamp: str, now: float) -> str:
    at = continuity._secs(stamp)
    if not at:
        return "at an unknown time"
    fmt = "%H:%M" if at - now < 20 * 3600 else "%a %d %b %H:%M"
    return "at " + datetime.datetime.fromtimestamp(at).strftime(fmt)


def _park_of(t: Any) -> dict[str, Any]:
    p = t.get("parked") if isinstance(t, dict) else None
    return p if isinstance(p, dict) and p.get("on") == QUOTA_RESET else {}


NO_POOL = "no engine of the work order can run it here: the parked message starts where it is"


def _users(m: dict[str, Any]) -> bool:
    """The user's own message: typed, or an option they clicked on the page."""
    return m.get("principal") == "user" or m.get("via") in ("button", "typed")


def waiting_for_reset(tid: str, t: Any) -> bool:
    """A work thread parked on "quota-reset" whose message still waits: queued, nobody holds the thread, it is not
    running, no message of the user's is queued on it (that one starts it anyway, but not on the protected supervisor
    past its reserve: _bound_thread) and no other wait of the board's holds it. A park the reserve made (park
    "reserve") keeps waiting with the user's message queued even once the reserve no longer binds (burnSoon, the
    reserve turned off): the reserve held that message too, so the wake starts the thread. Its board rest
    (t["limit"]) may be gone: limits.due takes that mark off once another message of the thread went on, and the park
    stays. Under the lock."""
    p, lim = _park_of(t), t.get("limit") if isinstance(t, dict) else None
    if (not p or tid == "ORCH" or t.get("status") == "done" or tid in store.procs or t.get("run") == "running"
            or t.get("hold") or t.get("held") or (isinstance(lim, dict) and lim.get("rest") != QUOTA_RESET)):
        return False
    waits, bound = False, None
    for m in store.state["messages"]:
        if m.get("thread") != tid or m.get("state") != "queued":
            continue
        if _users(m) and not p.get("reserve"):
            bound = _bound_thread(tid, t) if bound is None else bound
            if not bound:
                return False
        waits = waits or m.get("id") == p.get("msg")
    return waits


def _pool_handover(t: Any) -> bool:
    """A woken parked thread's session pushes its work for another provider (_queue_push with pool): its parked
    message waits until origin holds that push (_cloud_switch). Under the lock."""
    pending = t.get("redHandover") if isinstance(t, dict) else None
    return isinstance(pending, dict) and bool(pending.get("pool"))


def keeps_park(t: Any, msg: dict[str, Any]) -> bool:
    """A woken parked thread's own hand-over push turn starts or ends: the park stays (runs drops it at any other run's
    start and end), because its parked message still waits for that push to reach origin; the queue sweep leaves it
    to the hand-over and the page counts it as parked work. _cloud_switch ends the park. Under the lock."""
    return bool(msg.get("redHandover")) and _pool_handover(t) and bool(_park_of(t))


def push_queued(tid: str, t: Any) -> bool:
    """A woken parked thread whose session's hand-over push turn is still queued, not started (its start met another
    start of the thread, as when the rest's timer started the parked message while a round's wake queued the push):
    the queue sweep starts it (runs.stranded), the push turn first in line. Under the lock."""
    pending = t.get("redHandover") if isinstance(t, dict) else None
    if not _pool_handover(t) or not isinstance(pending, dict) or pending.get("awaiting"):
        return False
    return any(m.get("id") == pending.get("msg") and m.get("thread") == tid and m.get("state") == "queued"
               for m in store.state["messages"])


def _waits_for_push(t: Any, msg: dict[str, Any]) -> bool:
    """The message waits (stays queued) because its thread was woken onto another provider and its session's push has
    not reached origin yet: anything but the push turn itself, the user's own message, a review or a compaction. Under
    the lock."""
    if (not _pool_handover(t) or msg.get("redHandover") or _users(msg) or msg.get("review")
            or msg.get("compact")):
        return False
    if msg.get("state") in (None, "failed", "pending"):
        msg["state"] = "queued"
    return True


def _handover_on(tid: str, t: Any) -> bool:
    """A hand-over of the thread's cloud session is under way: its push turn is queued or running, or it ended and
    origin is awaited. Under the lock."""
    pending = t.get("redHandover") if isinstance(t, dict) else None
    if not isinstance(pending, dict):
        return False
    return bool(pending.get("awaiting")) or any(
        m.get("id") == pending.get("msg") and m.get("thread") == tid and m.get("state") in ("queued", "running", "steering")
        for m in store.state["messages"])


def push_first(tid: str, t: Any, queued: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The thread's queued hand-over push turn while the reserve binds its turns: every other message of the thread,
    the user's own included, waits for that hand-over (_waits_on_handover), so the push goes ahead of them
    (runs.cloud_next). None otherwise: the queue's own order holds. Under the lock."""
    pending = t.get("redHandover") if isinstance(t, dict) else None
    if not isinstance(pending, dict) or pending.get("awaiting") or not _bound_thread(tid, t):
        return None
    return next((m for m in queued if m.get("id") == pending.get("msg") and m.get("redHandover")), None)


def _waits_on_handover(tid: str, t: Any, msg: dict[str, Any], bound: bool) -> bool:
    """_waits_for_push; and a turn the reserve binds (_reserve_bound), the user's own included, waits for any hand-over
    of its session under way (a turn boundary's too): it runs where that hand-over takes the thread, never on the
    supervisor's session meanwhile. Under the lock."""
    if bound and _handover_on(tid, t):
        if msg.get("state") in (None, "failed", "pending"):
            msg["state"] = "queued"
        return True
    return _waits_for_push(t, msg)


def _unpark(t: Thread) -> None:
    """The park and its board rest end. Under the lock."""
    if _park_of(t):
        t.pop("parked", None)
    if isinstance(t.get("limit"), dict) and t["limit"].get("rest") == QUOTA_RESET:
        t.pop("limit", None)


def _stay_parked(t: Thread) -> None:
    """The park stays: the thread waits on the board, not on the user. No board rest is set for it: limits.due drops
    one once a later message of the thread went on (the hand-over push turn did), and every round's wake looks at the
    park anyway (_wake: _push_due, the provider's rank). A hold or a close owns the thread's state: only the park's
    own facts change then. Under the lock."""
    t["updated"] = store.now()
    if not (t.get("hold") or t.get("held") or t.get("status") == "done"):
        t.update(run="idle", needs="", status="working")


def _park_says(t: Thread, park: dict[str, Any], note: str, why: str, until: str, *, aside: bool = False,
               stay: bool = True) -> bool:
    """What a kept park waits for now, on the thread's row (t["now"]) and for ORCH (the park's note and why, quoted by
    orch.thread_now), instead of the reset it was parked for. `aside`: a passing state (a round without the session's
    provider); the note it replaces comes back once that is over (_note_back). `stay`: the thread's state is left
    alone, as it always is once a stop's question is on the row (park keepRow). True when it changed. Under the
    lock."""
    line = f"parked, waiting for {note}"
    if (park.get("note"), park.get("why"), park.get("until"), t.get("now")) == (note, why[:240], until, line):
        return False
    if aside:
        park.setdefault("noteBefore", [str(park.get("note") or ""), str(park.get("why") or ""),
                                       str(park.get("until") or "")])
    else:
        park.pop("noteBefore", None)
    park.update(note=note, why=why[:240], until=until)
    t["now"] = line
    if stay and not park.get("keepRow"):
        _stay_parked(t)
    return True


def _note_back(t: Thread, park: dict[str, Any]) -> bool:
    """The note a passing state replaced (_park_says aside) comes back. True when it changed. Under the lock."""
    before = park.pop("noteBefore", None)
    return bool(before) and _park_says(t, park, *before)


def _can_hand_over(t: Thread) -> bool:
    """The thread may leave its cloud session by a hand-over push at all: _cloud_switch cancels one of a read-only
    thread, of one that adopted a pull request, or while the controller is off, however often it is asked."""
    return on() and not agents.read_only(t) and not t.get("adoptedPr")


def _pushed_unsaved(park: dict[str, Any]) -> bool:
    """A hand-over push turn of the parked thread's session ran and its commit is not known on origin: the session
    holds work no other provider can see."""
    return bool(park.get("pushTries") or park.get("pushStopped"))


def _kept(park: dict[str, Any]) -> bool:
    """A park the wake keeps for the thread's session: its session was asked for a hand-over push (pushAsked; one did
    not go through, _pushed_unsaved, or a hold cancelled it), the policy refuses one (pushRefused), or the thread
    never leaves its session (noHandover). A round in which no provider answers does not release its parked build
    message onto the spent provider, and one without the session's own provider does not move the thread without its
    session (_wake)."""
    return _pushed_unsaved(park) or any(park.get(k) for k in ("pushAsked", "pushRefused", "noHandover"))


def _held_back(tid: str, t: Thread, pending: dict[str, Any]) -> dict[str, Any]:
    """The park of a woken parked thread whose hand-over did not move it: the one it has while its parked message
    waits, or the same park again (its hand-over's facts kept) when something took it off while the push was under
    way (a rest of the push turn's own, the user's send now on that turn, a user's turn) and that message still waits.
    A park whose message no longer waits ends. {} when no parked message waits. Under the lock."""
    queued = {m.get("id") for m in store.state["messages"] if m.get("thread") == tid and m.get("state") == "queued"}
    park = _park_of(t)
    if park and park.get("msg") in queued:
        return park
    if park:
        _unpark(t)                            # (its message went: deleted, or started by the user)
    if pending.get("after") not in queued:
        return {}
    t["parked"] = {"on": QUOTA_RESET, "msg": pending["after"], "at": store.now(), "note": "", "why": "", "until": "",
                   "onEngine": str(pending.get("from") or continuity.engine_of(t)), "engines": [], "pushAsked": True,
                   **{k: park[k] for k in PUSH_KEYS if k in park}}
    return t["parked"]


def _push_due(park: dict[str, Any], now: float) -> bool:
    """A woken parked thread's session may be asked for its hand-over push now: no push of it failed yet, or the next
    try's time has come and it has tries left (_next_try)."""
    return not park.get("pushStopped") and now >= continuity._secs(str(park.get("pushRetry") or ""))


def _next_try(tid: str, t: Thread, old: str, new: str, what: str) -> str:
    """A woken parked thread's hand-over push did not move it (`what` happened) while its provider still takes no
    build work (Red, or kept for supervision without the reserve's fallback): its parked build message does not run
    on that provider, and the thread keeps its session, with the work in it, and its park. The wake asks the session
    for another push POOL_PUSH_WAIT later, then twice that; after POOL_PUSH_TRIES pushes it asks no more and the
    parked message waits until the provider takes build work again (its reset, or its reserve lifted); ORCH hears that
    once. Returns what the park waits for now. Under the lock."""
    park = _park_of(t)
    now = time.time()
    tries = int(park.get("pushTries") or 0) + 1
    park["pushTries"] = tries
    park.pop("pushRefused", None)
    why = (f"{what}; {old} takes no build work now (kept for supervision or near its limit), so its build work stays "
           "off it and the thread keeps its session")
    if tries < POOL_PUSH_TRIES:
        park["pushRetry"] = continuity._stamp(now + POOL_PUSH_WAIT * 2 ** (tries - 1))
        note = (f"its {old} session's next hand-over push {_when(park['pushRetry'], now)} ({tries + 1} of "
                f"{POOL_PUSH_TRIES}), then {new}")
        _park_says(t, park, note, why, park["pushRetry"])
        return note
    park.pop("pushRetry", None)
    park["pushStopped"] = True
    note = f"{old} to take build work again: its session holds work that is not on origin"
    _park_says(t, park, note, why, _window_facts(old)[1])
    store.state.setdefault("restEvents", []).append(
        {"thread": tid, "kind": "rest",
         "line": f"its {old} session's hand-over did not go through in {tries} pushes: its parked work waits until "
                 f"{old} takes build work again"})
    return note


def _push_failed(tid: str, t: Thread, old: str, new: str, reason: str) -> None:
    """A woken parked thread's hand-over push is not on origin after POOL_PUSH_WAIT (or its answer can't prove one)
    while its provider still takes no build work: the park stays (_next_try). Under the lock."""
    note = _next_try(tid, t, old, new, f"its pushed work is not on origin ({reason})")
    park = _park_of(t)
    store.log_decision({"thread": tid, "decision": "red-handover-unverified", "from": old, "to": new,
                        "source": "rule", "cloud": True, "parked": True, "tries": park.get("pushTries"),
                        "retry": str(park.get("pushRetry") or ""),
                        "reason": f"{reason}; the parked message stays off {old} (no build work there) and the thread "
                                  f"keeps its session; it waits for {note}"})


def _push_refused(tid: str, t: Thread, park: dict[str, Any], old: str, new: str) -> bool:
    """The policy refuses a woken parked thread's hand-over push (_queue_push queued nothing) while its provider takes
    no build work: the park stays and its parked build message does not run there. Every round's wake asks the policy
    again (that costs no turn); the thread's row, the decision log and ORCH hear it once. True when it said so now.
    Under the lock."""
    if park.get("pushRefused"):
        return False
    park["pushRefused"] = store.now()
    _park_says(t, park, f"{old} to take build work again, or a hand-over push the policy allows",
               f"the policy refuses the {old} session's hand-over push; {old} takes no build work now, so its build "
               "work stays off it", _window_facts(old)[1])
    store.log_decision({"thread": tid, "decision": "red-handover-refused", "from": old, "to": new, "source": "rule",
                        "cloud": True, "resets": _window_facts(old)[1],
                        "reason": "the policy refuses the session's hand-over push; the parked message stays off "
                                  f"{old} (no build work there) until it takes build work again or a push is allowed"})
    store.state.setdefault("restEvents", []).append(
        {"thread": tid, "kind": "rest",
         "line": f"the policy refuses its {old} session's hand-over push: its parked work waits until {old} takes "
                 "build work again or the push is allowed"})
    return True


def _push_ended(t: Thread, pending: dict[str, Any]) -> bool:
    """A woken parked thread's hand-over push turn is over, but its end never reached the hand-over step
    (_cloud_switch): it failed, or it was answered and its end did not run that step (an unsaved transcript); one the
    user stopped or deleted ends the hand-over instead (_push_dropped). Seen a first time it is marked;
    PUSH_STUCK_SECS later it counts as ended, and its answer, if any, is checked like an awaited one
    (_confirm_handovers). A retry of that turn the board set (a rest for it) keeps it waiting. Under the lock."""
    push = next((m for m in store.state["messages"] if m.get("id") == pending.get("msg")), None)
    lim = t.get("limit")
    if (push is not None and push.get("state") in ("queued", "running", "steering", "intake", "pending")) or (
            isinstance(lim, dict) and lim.get("msg") == pending.get("msg")):
        pending.pop("stuckSince", None)
        return False
    since = continuity._secs(str(pending.get("stuckSince") or ""))
    if not since:
        pending["stuckSince"] = store.now()
        return False
    return time.time() - since >= PUSH_STUCK_SECS


def _push_dropped(tid: str, t: Thread, pending: dict[str, Any], state: str) -> None:
    """The user stopped a woken parked thread's hand-over push turn, or it was deleted (by the user, or by a stop on
    hold): the hand-over ends and the board asks that session for no other push turn (a run the user stopped is
    theirs). While its provider takes no build work (_keeps_off: also the supervisor past its reserve whose fallback
    takes build work only while no other provider can) the park stays and its parked message stays off that provider,
    until the provider takes build work again or the user starts it; the stop's own question stays on the row. Under
    the lock."""
    t.pop("redHandover", None)
    old, new = str(pending.get("from") or cloud.provider(t)), str(pending.get("to") or "")
    park = _held_back(tid, t, pending) if _keeps_off(tid, t, old, new, None) and t.get("status") != "done" else {}
    if park:
        park.update(pushStopped=True, keepRow=True)       # (the stop's question stays on the row from now on)
        park.pop("pushRetry", None)
        _park_says(t, park, f"{old} to take build work again: its hand-over push turn was {state}",
                   f"its {old} session's hand-over push turn was {state}, so no other one is asked; {old} takes no "
                   "build work now, so its build work stays off it", _window_facts(old)[1], stay=False)
    else:
        _unpark(t)
    store.log_decision({"thread": tid, "decision": "red-handover-cancelled", "from": old, "to": new, "source": "rule",
                        "cloud": True, "parked": bool(park),
                        "reason": f"the hand-over push turn was {state}: no other push is asked"
                                  + (f"; the parked message stays off {old} until it takes build work again"
                                     if park else "")})


def _stopped_on_purpose(push: dict[str, Any]) -> str:
    """'stopped' or 'deleted' when somebody stopped or deleted a hand-over push turn on purpose (the stop button or a
    stop order, runs.stop_run; the delete button; a stop on hold); '' for a turn the board itself cut off (a restart,
    a runner that died, a cloud turn it retired): that one counts as a push that did not go through (_push_ended)."""
    if push.get("state") == "stopped" and push.get("stoppedBy"):
        return "stopped"
    if push.get("state") == "deleted" and (push.get("deletedAt") or push.get("dropped") in ("hold", "stop-all")):
        return "deleted"
    return ""


def _mark_stale(tid: str, t: Thread) -> None:
    """The user's own message (or one they started past the pool) runs on a woken parked thread's session after its
    hand-over push turn ran: that push misses what this turn does, so it must not move the thread. The hand-over is
    marked stale and stays pending, so the parked message stays held (_waits_for_push) however the turn ends; its end
    (finish_turn, or _confirm_handovers if it never answers) asks the session for a new push instead (_cloud_switch).
    A push turn still queued runs after this turn and takes its work along. Under the lock."""
    pending = t.get("redHandover")
    if not isinstance(pending, dict) or pending.get("stale"):
        return
    push = next((m for m in store.state["messages"] if m.get("id") == pending.get("msg")), None)
    if push is not None and push.get("state") == "queued":
        return
    t["redHandover"] = {**pending, "stale": store.now()}
    store.log_decision({"thread": tid, "decision": "red-handover-stale", "source": "rule", "cloud": True,
                        "from": str(pending.get("from") or ""), "to": str(pending.get("to") or ""),
                        "reason": "the user's message runs on the session after its hand-over push: that push misses "
                                  "its work, so it moves nothing; the session is asked for a new push afterwards"})


def sweep_leaves(tid: str, t: Any) -> bool:
    """The queue sweep leaves a parked thread's queue to its wake (runs.stranded, runs._sweep_waits): it waits for a
    reset (waiting_for_reset), or somebody holds a thread whose park still holds its message: a park kept after a
    hand-over has no board rest to wait on, so the sweep would take each stay for a refusal and fail the message; the
    wake takes it once the hold ends. Its hand-over push turn, once queued, starts from the sweep (push_queued).
    Under the lock."""
    if push_queued(tid, t):
        return False
    if waiting_for_reset(tid, t):
        return True
    p = _park_of(t)
    if not p or not (t.get("hold") or t.get("held")) or t.get("status") == "done":
        return False
    mine = [m for m in store.state["messages"] if m.get("thread") == tid and m.get("state") == "queued"]
    return any(m.get("id") == p.get("msg") for m in mine) and not any(_users(m) for m in mine)


def lift_park(tid: str, t: Any, msg: dict[str, Any], how: str = "send now") -> None:
    """The user starts a message of a thread (send now, Run all, the play key): it starts past a spent pool, once
    (quotaPass), parked or not, as the user's own words and clicks do; a park for a reset ends with it. Any other
    message of the thread checks the pool again when its turn comes. Not past the supervisor's reserve: a park of a
    thread whose turn would run on the protected supervisor past it stays (_reserve_bound: only another engine, the
    supervisor's reset or burnSoon, or the reserve's fallback with no other engine starts it). Under the lock."""
    msg["quotaPass"] = True
    if not _park_of(t):
        return
    if _reserve_bound(tid, t, msg):
        engine = continuity.engine_of(t)
        store.log_decision({"thread": tid, "decision": "quota-reset-park-kept", "source": "rule",
                            "reason": f"the user's {how} starts no build turn on {engine}: it is kept for supervision "
                                      "(its usage reserve), so the message starts once another engine can take it or "
                                      f"{engine} resets"})
        return
    _unpark(t)
    store.log_decision({"thread": tid, "decision": "quota-reset-park-lifted", "source": "user",
                        "reason": f"the user's {how} starts the message past the spent build pool"})


def _parkable(tid: str, t: Any, msg: dict[str, Any]) -> bool:
    """Board work the pool rule may hold: a work thread's own run (not the orchestrator, a review, a probe, a compaction
    or a cloud hand-over push turn) on an engine of the work order, on a thread the user did not write to meanwhile
    (their message starts anyway)."""
    if (not isinstance(t, dict) or tid == "ORCH" or continuity.kind_of(tid, t) != "work" or t.get("status") == "done"
            or msg.get("review") or msg.get("compact") or msg.get("redHandover") or t.get("redHandover")
            or continuity.engine_of(t) not in continuity.order("work")):
        return False
    return not _users(msg) and not any(m.get("thread") == tid and _users(m) and m.get("state") == "queued"
                                       for m in store.state["messages"])


def hold_for_reset(tid: str, msg: dict[str, Any]) -> bool:
    """runs.start_run's first guard. With pool_cycling on, a work run whose build pool is spent (every engine of the
    work order Red or out, a reserved supervisor left out) does not start and pages nobody: the thread is parked on
    "quota-reset" (t["parked"], with the soonest reset of the pool) under a board rest (t["limit"], rest
    "quota-reset", that tries the message again at that reset at the latest), its message stays queued, and
    wake_parked_work starts it as soon as an engine is back. A message with a pass (quotaPass, once: the user's send
    now, Run all or play key, or the wake that checked the pool) runs.

    The supervisor reserve holds before every work or review turn, with pool cycling on or off and whoever sent the
    message (_reserve_bound): a turn that would run on the protected supervisor past its reserve starts on the greenest
    engine that may take it instead (_off_reserve; _leave_reserve, or for a cloud session a hand-over push first,
    _reserve_push), or, with none, it waits parked the same way and is woken the same way. Only the supervisor's
    burnSoon window (reserved() is False then) or the reserve's fallback with no other engine lets it run there; a pass
    does not. True when held."""
    settings = continuity.settings()
    cycling = pool_cycling(settings)
    with store.lock:
        t = store.state["threads"].get(tid)
        passed = bool(msg.pop("quotaPass", False))
        bound = _reserve_bound(tid, t, msg, settings)
        if (bound or not passed) and _waits_on_handover(tid, t, msg, bound):
            return True                       # woken onto another provider: its session's push reaches origin first
        park = _park_of(t)
        marked = bool(park)
        if (cycling and not passed and marked and _kept(park) and park.get("msg") == msg.get("id") and not _users(msg)
                and continuity.engine_of(t) not in continuity.order("work")):
            return True                       # (kept for its session on an engine that left the work order: the
                                              # wake decides, _wake)
        if not bound and (not cycling or passed or not _parkable(tid, t, msg)):
            if marked and not msg.get("review") and not msg.get("compact") and not msg.get("redHandover"):
                _unpark(t)                    # this run goes ahead (the user's message, a pass, the board's own turn,
                                              # or the rule turned off): the park is over
            if (passed or _users(msg)) and _pool_handover(t) and not msg.get("redHandover") \
                    and not msg.get("review") and not msg.get("compact"):
                _mark_stale(tid, t)           # (the pending push would miss what this turn does)
            return False
        snap = dict(t)
    kind = continuity.kind_of(tid, snap)
    is_cloud = bool(snap.get("cloud"))
    ready = cloud.available_providers() if is_cloud else None       # (outside the lock: CLI checks)
    local = None if is_cloud else local_ready(snap, kind)
    now = time.time()
    push: dict[str, Any] | None = None
    first = timer = said = False
    with store.lock:
        t = store.state["threads"].get(tid)
        bound = _reserve_bound(tid, t, msg, settings)
        if _waits_on_handover(tid, t, msg, bound):
            return True                       # a wake handed the thread over while the pool was read (another watch)
        _drop_stale_park(tid, t, msg)
        parkable = cycling and not passed and _parkable(tid, t, msg)
        if (not bound and not parkable) or msg.get("state") not in (None, "queued", "failed", "pending"):
            return False
        pool = build_pool(t, tid, cloud_only=is_cloud, available_cloud=ready, ready_local=local, now=now,
                          settings=settings, kind=kind)
        own = continuity.engine_of(t)
        target = _off_reserve(own, pool, now, settings, kind, _reviewed(t)) if bound else own
        if target is None:                    # no other engine may take it and no fallback: it waits, parked
            if not _kept(_park_of(t)):
                first = _park(tid, t, msg, pool, now, settings, reserve=True)
            elif msg.get("state") in (None, "failed", "pending"):
                msg["state"] = "queued"       # (a park kept for its session: the wake says what it waits for)
        elif target != own and _park_of(t):
            timer = True                      # (parked: the wake moves it, with every other parked thread)
        elif target != own:
            if not _pushes_first(t, own, pool, now, ready):
                _leave_reserve(tid, t, msg, own, target)
                return False                  # (its turn starts on target)
            push = _reserve_push(tid, t, msg, own, target, pool, now, settings)
            said = True
        elif not parkable:                    # the reserve's fallback and no other engine: it runs on the supervisor
            _unpark(t)
            return False
        else:
            timer = not exhausted(pool)
            if timer and not _park_of(t):
                _unpark(t)
                return False
            first = False if timer else _park(tid, t, msg, pool, now, settings)
    if timer:                                 # the rest's own timer ran out before a wake: the wake itself runs now
        return _timer_wake(tid, msg, now)
    store.save_and_push()
    from . import limits, runs
    if first or said:
        limits.flush_rest_events()
    if push is not None:
        runs.start_run(tid, push)             # its session's hand-over push turn goes first
    return True


def _drop_stale_park(tid: str, t: Thread, msg: dict[str, Any]) -> None:
    """A park whose own message no longer waits (deleted, or it ran) holds nothing: it ends before another message of
    the thread is checked against the pool and the reserve, so that message is not handed to a wake that skips the
    thread (waiting_for_reset). Under the lock."""
    park = _park_of(t)
    if park and park.get("msg") != msg.get("id") and not any(
            m.get("id") == park.get("msg") and m.get("thread") == tid and m.get("state") == "queued"
            for m in store.state["messages"]):
        _unpark(t)


def _timer_wake(tid: str, msg: dict[str, Any], now: float) -> bool:
    """A parked thread's rest timer started its message before any wake, and its pool can take work again: the wake
    runs as every round runs it (_wake), for every parked thread at once and with ORCH's one line for all of them, this
    one included. False when this message is the one the wake let start: the caller goes on with it. True while it
    stays queued: another wake is busy and starts it, the wake handed the thread over first (its session's push turn
    runs) or started its parked message, or it found nothing to wake it on yet (the next round's wake tries again).
    Outside the lock."""
    if not _wake_lock.acquire(blocking=False):
        return True
    try:
        _wake(now, starting=(tid, str(msg.get("id") or "")))
    finally:
        _wake_lock.release()
    with store.lock:
        stored = next((m for m in store.state["messages"] if m.get("id") == msg.get("id") and m.get("thread") == tid),
                      msg)
        passed = bool(stored.pop("quotaPass", False)) | bool(msg.pop("quotaPass", False))
    return not passed


def _park(tid: str, t: Thread, msg: dict[str, Any], pool: dict[str, float], now: float,
          settings: dict[str, Any], *, reserve: bool = False, quiet: bool = False, note: str = "",
          to: str = "") -> bool:
    """Parks the thread on "quota-reset". A thread has one park, on its oldest held message (the one its queue starts
    first): a later board message of a parked thread just stays queued behind it. True when it is the first thread
    parked (ORCH hears that once). `reserve`: its turn would run on the protected supervisor past its reserve and no
    other engine may take it (_off_reserve); the supervisor's own reset counts among the returns it waits for. `quiet`:
    no line for ORCH (a park only while its session pushes its work, _reserve_push), `to`: the engine it moves to then.
    Under the lock."""
    prev = _park_of(t)
    held = prev.get("msg")
    if held and held != msg.get("id") and any(m.get("id") == held and m.get("thread") == tid
                                              and m.get("state") == "queued" for m in store.state["messages"]):
        if msg.get("state") in (None, "failed", "pending"):
            msg["state"] = "queued"
        return False
    own, kind = continuity.engine_of(t), continuity.kind_of(tid, t)
    if reserve and own not in pool:
        pool = {**pool, own: build_rank(own, kind, now, settings)}
    nxt = next_build_reset(pool, now, settings)
    stamp = str(nxt["at"]) if nxt else ""
    until = continuity._stamp((continuity._secs(stamp) if stamp else now + RECHECK_SECS) + MARGIN_SECS)
    note = note or (f"a build subscription to reset (next: {nxt['engine']} {_when(stamp, now)})" if nxt
                    else "a build subscription to reset")
    ranks = ", ".join(f"{e} {_rank_word(r)}" for e, r in pool.items())
    by_reserve = reserve and not (kind == "work" and pool_cycling(settings) and exhausted(pool))
    why = (f"{own} is kept for supervision (its usage reached the reserve): its session pushes its work first, then "
           f"this turn starts on {to}. Nothing for you to do" if reserve and to else
           f"{own} is kept for supervision (its usage reached the reserve) and no other engine can take this turn here "
           f"({ranks}): the board starts it once one can, or once {own} resets. Nothing for you to do" if by_reserve else
           f"every engine of the work order is near its usage limit or out ({ranks}): the board starts this message "
           "once one is back. Nothing for you to do")
    again = held == msg.get("id") if prev else False
    first = not any(waiting_for_reset(x, other) for x, other in store.state["threads"].items())
    if msg.get("state") in (None, "failed", "pending"):
        msg["state"] = "queued"
    t["limit"] = {"rest": QUOTA_RESET, "what": "run", "prestart": True, "msg": msg.get("id"), "until": until,
                  "at": store.now(), "why": why[:240]}
    t["parked"] = {"on": QUOTA_RESET, "note": note, "why": why[:240], "msg": msg.get("id"), "until": stamp,
                   "at": str(prev.get("at") or store.now()) if again else store.now(),
                   "onEngine": own, "engines": list(pool),
                   **({"engine": nxt["engine"], "source": nxt["source"]} if nxt else {}),
                   **({"reserve": True} if reserve else {}),
                   **({k: prev[k] for k in PUSH_KEYS if k in prev} if again else {})}   # (its failed pushes count on)
    t.pop("slotWait", None)
    t.update(run="idle", needs="", updated=store.now())
    t["status"] = "working"
    t["now"] = f"waiting for reset: {note}"
    if not again:
        store.log_decision({"thread": tid, "decision": "quota-reset-park", "source": "rule", "until": until,
                            "engines": {e: _rank_word(r) for e, r in pool.items()}, "nextReset": nxt or {},
                            "message": str(msg.get("text") or "")[:200], "reason": why})
    if first and not again and not quiet:
        store.state.setdefault("restEvents", []).append(
            {"thread": "BOARD", "kind": "rest",                                 # (an event line keeps 160 characters)
             "line": (f"{own} kept for supervision, no other engine free: build work waits until" if by_reserve
                      else "all build engines Red or out: new work parks until")
                     + (f" {nxt['engine']} resets {_when(stamp, now)}" if nxt else " one resets")
                     + (", then starts by itself; nothing for the user" if by_reserve
                        else ", then starts by itself; supervision goes on, nothing for the user")})
    return first and not again and not quiet


def _best_build(pool: dict[str, float], old: str, now: float, settings: dict[str, Any], kind: str = "work") -> str:
    """The greenest engine of the pool: the thread's own when it is as green, else the first in the work order (a
    review's: the review order); with prefer_expiring_quota, the Green one whose spare allowance resets soonest."""
    best = min(pool.values())
    ordered = [e for e in continuity.order(kind) if pool.get(e) == best]
    if best == 0 and settings.get("prefer_expiring_quota") is True:
        burn = {e: _burn_time(e, now, settings) for e in ordered}
        soonest = min(burn.values(), default=math.inf)
        if soonest < math.inf:
            return min(ordered, key=lambda e: (burn[e], ordered.index(e)))
    return old if old in ordered else ordered[0]


def _wake_target(t: Thread, pool: dict[str, float], now: float, settings: dict[str, Any]) -> str:
    """The engine a woken thread runs on (_best_build). It stays where it is when somebody moved it to another engine
    while it was parked, and when it is a cloud thread with a session on a provider that takes build work again (Green
    or Yellow): that session goes on. A cloud thread without a session goes to the best provider like a local thread;
    one whose session is on a provider that is Red or kept for supervision goes there too, after that session pushed
    its work (_pushes_first). Under the lock."""
    old = continuity.engine_of(t)
    if not pool or _park_of(t).get("onEngine", old) != old:
        return old
    if t.get("cloud") and t.get("cloudSid") and pool.get(old, 3) <= 1:
        return old
    return _best_build(pool, old, now, settings)


def _pushes_first(t: Thread, old: str, pool: dict[str, float], now: float,
                  ready: frozenset[str] | set[str] | None = None) -> bool:
    """A woken cloud thread leaves a session that can still run a turn here (its provider is available and not out;
    `ready`: the available providers, for a provider outside the work order, as a supervisor somebody picked): the
    session pushes its work before the thread moves (_queue_push), so nothing it did is left behind. A provider that
    is out or unavailable can't run that turn: the thread moves at once, on its last confirmed branch."""
    return bool(t.get("cloud") and t.get("cloudSid") and (old in pool or (ready is not None and old in ready))
                and not continuity.is_out(old, continuity._stamp(now)))


def _leave_reserve(tid: str, t: Thread, msg: dict[str, Any], own: str, target: str) -> None:
    """A turn the reserve binds starts on `target` instead of the protected supervisor: a fresh conversation there, with
    a hand-over note when the thread worked before (_move; its folder's work stays where it is), recorded as a reserve
    move (movedFrom kind "reserve", as at a turn boundary: the return rule brings it back only once the reserve no
    longer holds). Under the lock."""
    resets = _window_facts(own)[1]
    _move(tid, t, msg, own, target, why=RESERVE_WHY)
    _unpark(t)
    moved = {"from": own, "to": target, "why": RESERVE_WHY, "kind": "reserve", "until": resets, "at": store.now(),
             "msg": str(msg.get("id") or ""), **({"cloud": True} if t.get("cloud") else {})}
    t.setdefault("failovers", []).append(moved)
    t["movedFrom"] = moved
    t["now"] = continuity.row_note(t)
    store.log_decision({"thread": tid, "decision": "reserve-move", "from": own, "to": target, "source": "rule",
                        "resets": resets, "message": str(msg.get("text") or "")[:200],
                        "reason": f"{own} is kept for supervision (its usage reached the reserve): this turn starts on "
                                  f"{target} instead"})


def _reserve_push(tid: str, t: Thread, msg: dict[str, Any], own: str, target: str, pool: dict[str, float],
                  now: float, settings: dict[str, Any]) -> dict[str, Any] | None:
    """A cloud thread whose session is on the protected supervisor past its reserve gets a turn that must not run
    there: it parks (on the reserve, ORCH not told) and its session first pushes its work in one hand-over turn, as a
    woken parked thread's does (_wake); the turn starts on `target` once origin holds that push (_cloud_switch), and a
    push that fails keeps it parked off the supervisor (_keeps_off). Returns that push turn; None when none is asked
    (the thread never leaves its session, or the policy refuses the push): it stays parked then, saying why. Under the
    lock."""
    _park(tid, t, msg, pool, now, settings, reserve=True, quiet=True,
          note=f"its {own} session's hand-over push, then {target}", to=target)
    park = _park_of(t)
    if not _can_hand_over(t):
        park["noHandover"] = True
        _park_says(t, park, f"{own} to take build work again: this thread does not leave its session",
                   "a read-only thread, one with an adopted pull request, or the controller off does not hand over; "
                   f"{own} is kept for supervision, so its build work stays off it", _window_facts(own)[1])
        return None
    push = _queue_push(tid, t, own, target, RESERVE_WHY, str(msg.get("id") or ""), pool=True)
    if push is None:
        _push_refused(tid, t, park, own, target)
        return None
    park["pushAsked"] = True              # (kept for its session from now on: _kept)
    return push


POOL_WHY = "usage limit (every build subscription was near its limit)"     # a woken parked thread's hand-over note


def _move(tid: str, t: Thread, msg: dict[str, Any], old: str, new: str, why: str = POOL_WHY) -> None:
    """A parked thread goes on on another engine: a fresh conversation there, with a hand-over when it worked before
    (a cloud thread moves this way only without a session to keep or off a provider that can't run one; else its
    session pushes its work first, _pushes_first). Not a failover (its chain stays unspent, and nothing moves it
    back). `why` reads in its hand-over note. Under the lock."""
    from_cloud = bool(t.get("cloud"))
    worked = any(m.get("thread") == tid and m.get("state") == "answered" for m in store.state["messages"])
    branch = continuity._cloud_branch(tid, t) if from_cloud and worked else ""
    continuity.keep_named(t)
    if from_cloud:
        for k in cloud.KEYS:
            t.pop(k, None)
        t.update(cloud=True, cloudProvider=new)
    t.pop(continuity.SIDS.get(new, ""), None)
    t["engine"] = new
    t["model"] = (continuity._cloud_default_model(tid, t, new) if from_cloud
                  else "" if new == continuity.CODEX_NAME else continuity.model_for(new, t))
    if worked:
        t["handoverNote"] = continuity.handover_note(tid, t, old, new, why, "", branch, from_cloud=from_cloud,
                                                     to_cloud=from_cloud)
    msg["now"] = True


def wake_parked_work(now: float | None = None) -> list[str]:
    """Every round (orch.WATCHES), and after quota.tick and comeback.tick: once a build engine is back below Red (a
    reset rolled over, an outage cleared), the work threads parked on "quota-reset" move to the best engine of the work
    order (_wake_target: build_rank, burnSoon), lose their park and start; runs.start_run keeps the normal slot limits.
    ORCH hears one line, "<engine> reset (Green): woke N parked work threads". With pool_cycling turned off, every
    parked thread starts where it is, but one whose turn the supervisor reserve keeps off its engine (_wake). Returns
    the threads woken. Never blocks on another wake, and costs nothing
    while no thread is parked."""
    if not _wake_lock.acquire(blocking=False):
        return []
    try:
        moved = _confirm_handovers()
        return moved + [tid for tid in _wake(time.time() if now is None else now) if tid not in moved]
    finally:
        _wake_lock.release()


def _confirm_handovers() -> list[str]:
    """Woken parked threads whose session's push had not reached origin when its turn ended (_cloud_switch: awaiting):
    origin is checked again (verify_wip, outside the lock), and a thread whose push is there now moves to its new
    provider and starts its parked message, once. One past POOL_PUSH_WAIT stays on its session: its parked message
    stays parked while that provider takes no build work (the wake asks for another push later, _push_failed), and
    runs there only once it does, or with the reserve's fallback. A push turn the user stopped or deleted ends the
    hand-over (_push_dropped). Returns the threads whose parked message it started."""
    dropped = False
    with store.lock:
        waiting = []
        for tid, t in store.state["threads"].items():
            pending = t.get("redHandover")
            if (not _pool_handover(t) or not isinstance(pending, dict) or tid in store.procs
                    or t.get("run") == "running"):
                continue
            if not pending.get("awaiting"):
                push = next((m for m in store.state["messages"] if m.get("id") == pending.get("msg")), None)
                stopped = _stopped_on_purpose(push) if push is not None else ""
                if stopped:
                    _push_dropped(tid, t, pending, stopped)
                    dropped = True
                    continue
                if not _push_ended(t, pending):
                    continue
                # its push turn ended without the hand-over step: checked like an awaited one from now on
                pending = t["redHandover"] = {**pending, "awaiting": True, "awaitingSince": store.now(),
                                              "checked": store.now()}
                pending.pop("stuckSince", None)
            push = next((m for m in store.state["messages"] if m.get("id") == pending.get("msg")), None)
            waiting.append((tid, dict(t), str((push or {}).get("answer") or "")))
    if not waiting:
        if dropped:
            store.save_and_push()
        return []
    ready = cloud.available_providers()
    proofs = {tid: verify_wip(tid, snap, answer) for tid, snap, answer in waiting}     # (git against origin)
    starts: list[tuple[str, dict[str, Any]]] = []
    with store.lock:
        for tid, snap, _ in waiting:
            t = store.state["threads"].get(tid)
            pending = t.get("redHandover") if isinstance(t, dict) else None
            if (not isinstance(t, dict) or not isinstance(pending, dict) or pending != snap.get("redHandover")
                    or tid in store.procs or t.get("run") == "running"):
                continue
            moved = _cloud_switch(tid, t, pending, str(pending.get("msg") or ""), proofs[tid], ready)
            nxt = next((m for m in store.state["messages"] if m.get("id") == pending.get("after")
                        and m.get("thread") == tid and m.get("state") == "queued"), None)
            if nxt is not None and (moved or not (_pool_handover(t) or _park_of(t))):
                starts.append((tid, nxt))     # (moved; or it gave up waiting where the parked message may run)
    store.save_and_push()
    from . import limits, runs
    limits.flush_rest_events()                # (a session that stopped getting push turns: ORCH hears it)
    for tid, nxt in starts:
        runs.start_run(tid, nxt)
    return [tid for tid, _ in starts]


def _wake(now: float, starting: tuple[str, str] = ("", "")) -> list[str]:
    """`starting`: (thread, message) whose start is already going (_timer_wake): when the wake lets that very message
    start, it leaves the start to the caller.

    A parked thread whose turn would run on the protected supervisor past its reserve (_bound_thread) is woken by the
    same rules, also while pool cycling is off: onto the engine _off_reserve names (a cloud session pushing its work
    first), on its own engine only by the reserve's fallback with no other engine, else it stays parked."""
    settings = continuity.settings()
    cycling = pool_cycling(settings)
    with store.lock:
        parked = [(tid, dict(t), _bound_thread(tid, t, settings)) for tid, t in store.state["threads"].items()
                  if waiting_for_reset(tid, t)]
    if not parked:
        return []
    pooled_snaps = [(tid, s) for tid, s, bound in parked if cycling or bound]
    ready = cloud.available_providers() if any(s.get("cloud") for _, s in pooled_snaps) else None
    local = {tid: local_ready(s, continuity.kind_of(tid, s))                                  # (outside the lock)
             for tid, s in pooled_snaps if not s.get("cloud")}
    woken: list[tuple[str, dict[str, Any], str, str, str, str]] = []    # (tid, msg, old, new, engine back, report)
    starts: list[tuple[str, dict[str, Any]]] = []
    kept: list[str] = []                      # threads whose park changed while it stays (saved too)
    work_order = list(continuity.order("work")) if pooled_snaps else []   # (one read: an empty one means unknown)
    with store.lock:
        for tid, _, _ in sorted(parked, key=lambda x: str(_park_of(x[1]).get("at") or "")):
            t = store.state["threads"].get(tid)
            if not isinstance(t, dict) or not waiting_for_reset(tid, t) or isinstance(t.get("redHandover"), dict):
                continue                      # (a hand-over under way settles it: _cloud_switch, _confirm_handovers)
            park = _park_of(t)
            msg = next((m for m in store.state["messages"] if m.get("id") == park.get("msg") and m.get("thread") == tid),
                       None)
            if msg is None:
                continue
            old = new = came = continuity.engine_of(t)
            push, retried, gone = None, False, False
            bound = _bound_thread(tid, t, settings)
            if cycling or bound:
                kind = continuity.kind_of(tid, t)
                pool = build_pool(t, tid, cloud_only=bool(t.get("cloud")), available_cloud=ready,
                                  ready_local=local.get(tid), now=now, settings=settings, kind=kind)
                rest = isinstance(t.get("limit"), dict) and t["limit"].get("rest") == QUOTA_RESET
                kept_park = _kept(park)
                # (a session kept on a provider the owner took off the work order; not the supervisor past its
                # reserve: its turns follow the reserve, in the order or not, and their pushes the usual tries)
                gone = kept_park and bool(work_order) and old not in work_order and not bound
                target = _off_reserve(old, pool, now, settings, kind, _reviewed(t)) if bound else old
                blocked = (target is None or (target == old and cycling and kind == "work" and old in pool
                                              and exhausted(pool))) if bound else bool(pool) and exhausted(pool)
                if not gone and (blocked or (not pool and (rest or kept_park))):
                    if pool and old in pool and _note_back(t, park):
                        kept.append(tid)      # (its provider answers again: what it waited for before)
                    continue                  # (no engine can run it here right now: its rest's timer, or for a park
                                              # kept for its session the next round, tries again)
                if gone and build_rank(old, "work", now, settings) >= 2:
                    # the owner took old off the work order: moving would leave the session behind, and old takes
                    # no build work; it waits for old (ORCH hears it once: a person may decide)
                    if _park_says(t, park, f"{old} to take build work again: it is no longer in the work order",
                                  f"{old} left the work order while this thread's session is kept on it; {old} takes "
                                  "no build work now, so its build work stays off it", _window_facts(old)[1]):
                        kept.append(tid)
                    if not park.get("goneSaid"):
                        park["goneSaid"] = True
                        kept.append(tid)
                        store.state.setdefault("restEvents", []).append(
                            {"thread": tid, "kind": "rest",
                             "line": f"its session is kept on {old}, which left the work order: its parked work waits "
                                     f"until {old} takes build work again, or a person starts it"})
                    continue
                if gone:
                    came = ""                 # old left the work order but takes build work: the pool rule no longer
                                              # holds this thread (_parkable), and moving would leave its session
                                              # behind: its parked message starts on its session
                elif pool:
                    new = (target or old) if bound else _wake_target(t, pool, now, settings)
                    seen = ready if bound else None   # (a supervisor somebody picked outside the order: its session)
                    off = pool.get(old, 3) >= 2 or (bound and new != old)   # (its build work stays off old: no turn
                                                      # there, not even by the fallback while another engine can)
                    if new != old and pool.get(old, 3) >= 2 and kept_park and not _pushes_first(t, old, pool, now,
                                                                                                  seen):
                        # its session is kept and its provider can't run a turn here now: moving would leave that
                        # session behind (with work that is not on origin), and old takes no build work; it waits
                        if _park_says(t, park, f"{old} to run its session again" + (
                                ": it holds work that is not on origin" if _pushed_unsaved(park)
                                else ": this thread keeps its session"),
                                f"{old} can't run a turn here now (out or unavailable); moving now would leave its "
                                "session behind", _window_facts(old)[1], aside=True):
                            kept.append(tid)
                        continue
                    if new != old and _pushes_first(t, old, pool, now, seen):
                        why = RESERVE_WHY if reserved(old, now, settings) else RED_WHY
                        tries, asked_before = int(park.get("pushTries") or 0), bool(park.get("pushAsked"))
                        if _push_due(park, now) and _can_hand_over(t):
                            push = _queue_push(tid, t, old, new, why, str(msg.get("id") or ""), pool=True)
                            if push is None and off and _push_refused(tid, t, park, old, new):
                                kept.append(tid)
                        if push is None and off:
                            # no push now (the policy refuses it, an earlier one failed and the next try is later, or
                            # this thread never leaves its session): its build work stays parked, off the spent provider
                            if not _can_hand_over(t):
                                park["noHandover"] = True
                                said = _park_says(
                                    t, park, f"{old} to take build work again: this thread does not leave its session",
                                    "a read-only thread, one with an adopted pull request, or the controller off does "
                                    f"not hand over; {old} takes no build work now", _window_facts(old)[1])
                            else:             # (what it waited for before a round without its provider)
                                said = _note_back(t, park)
                            if said:
                                kept.append(tid)
                            continue
                        for k in ("pushRefused", "noHandover", "noteBefore", "keepRow", "goneSaid"):
                            park.pop(k, None)
                        if push:
                            park["pushAsked"] = True          # (kept for its session from now on: _kept)
                        retried = bool(push) and (tries > 0 or asked_before)   # (another push: no reset to report)
                        new = new if push else old    # (the reserve's fallback lets it take the work: it starts there)
                    elif new != old:
                        _move(tid, t, msg, old, new, RESERVE_WHY if bound else POOL_WHY)
                    if bound:                 # (the engine back: none when it takes the turn though Red, pool cycling
                        came = new if new != old and pool.get(new, 3) < 2 else ""   # off, or by the fallback)
                    else:
                        came = new if pool.get(new, 3) < 2 else min(pool, key=lambda e: pool[e])   # the engine back
                else:
                    came = ""                 # no engine of the work order can run it here: the pool rule no longer
                                              # applies (as at its first start), and it is no reset to report
            if push is None:
                _unpark(t)
                msg["quotaPass"] = True       # (the pool was just checked: its start does not check it again)
            # (with a push the park stays until origin holds it: _cloud_switch then starts the parked message once)
            t["now"] = (NO_POOL if not came else f"woken: {came} can take build work again"
                        + (f"; runs on {new}" if came != new else "")
                        + (f" (moving from {old}: its session pushes its work first)" if push
                           else f" (moved from {old})" if new != old else "")
                        ) if cycling or bound else "pool cycling is off: the parked message starts again"
            if bound and not came:
                t["now"] = (f"{old} is kept for supervision and no other engine can take this turn: the reserve's "
                            f"fallback runs it there" if new == old else
                            f"{old} is kept for supervision: the parked message runs on {new}"
                            + (" (its session pushes its work first)" if push else f" (moved from {old})"))
            if retried:
                t["now"] = (f"{old} hand-over, push {int(park.get('pushTries') or 0) + 1} of {POOL_PUSH_TRIES}: its "
                            f"session pushes its work again, then {new} takes over")
            elif gone:
                t["now"] = f"{old} is no longer in the work order: the parked message starts on its session"
            t["updated"] = store.now()
            store.log_decision({"thread": tid, "decision": "red-handover-retry" if retried else "quota-reset-wake",
                                "source": "rule", "from": old, "to": new, "since": str(park.get("at") or ""),
                                "reason": t["now"], **({"handover": push["id"]} if push else {}),
                                **({"tries": int(park.get("pushTries") or 0)} if retried else {})})
            # ORCH's line: an engine back, or a start without a reset (pool cycling off, the reserve's fallback, a move
            # onto an engine that takes the turn though Red); none for a retried push (it heard of its reset already)
            # or a thread no engine of the work order can run here (no reset)
            report = ("" if retried else "back" if (cycling or bound) and came
                      else "again" if bound or not cycling else "")
            woken.append((tid, msg, old, new, report and came, report))
            starts.append((tid, push or msg))
        for line in _wake_lines(woken, cycling, now, settings):
            store.state.setdefault("restEvents", []).append({"thread": "BOARD", "kind": "rest", "line": line})
    if not woken:
        if kept:
            store.save_and_push()
            from . import limits
            limits.flush_rest_events()        # (a refused push: ORCH hears it)
        return []
    store.save_and_push()
    from . import limits, runs
    limits.flush_rest_events()
    for tid, first in starts:
        if (tid, str(first.get("id") or "")) != starting:
            runs.start_run(tid, first)        # (the push turn first: the parked message waits behind it)
    return [w[0] for w in woken]


def _wake_lines(woken: list[tuple[str, dict[str, Any], str, str, str, str]], cycling: bool, now: float,
                settings: dict[str, Any]) -> list[str]:
    """ORCH's one line for a wake: the engine that is back below Red (the one most woken threads owe their start to),
    its level, the threads and where they run (a cloud thread whose session moves pushes its work there first), for the
    threads the pool rule or the supervisor reserve woke onto it (report "back"). Threads that start again without a
    reset to report (report "again": pool cycling off, the reserve's fallback, a move off the supervisor onto an engine
    that takes the turn though Red) follow in the same line, or have it to themselves. Threads released because no
    engine of the work order can run them here are no reset, and a retried push was reported already: no word."""
    line = ""
    back = [w for w in woken if w[5] == "back"]
    if back:
        n = len(back)
        listed = ", ".join(w[0] for w in back[:6]) + (", …" if n > 6 else "")
        targets, came = [w[3] for w in back], [w[4] for w in back]
        engine = max(dict.fromkeys(came), key=came.count)
        word = _rank_word(build_rank(engine, "work", now, settings)).capitalize()
        line = (f"{engine} reset ({word}): woke {n} parked work thread{'s' if n != 1 else ''}, nothing for the user to "
                "do; on " + ", ".join(sorted(set(targets))) + f": {listed}")
    again = [w for w in woken if w[5] == "again"]
    if again:                                 # (the instruction comes before the ids: an event line keeps 160 characters)
        n = len(again)
        listed = ", ".join(w[0] + (f" on {w[3]}" if w[3] != w[2] else "") for w in again[:6]) + (", …" if n > 6 else "")
        if line:
            line += f"; {n} more start{'s' if n == 1 else ''} again: {listed}"
        else:
            stay = all(w[3] == w[2] for w in again)
            cause = ("pool cycling is off: " if not cycling else
                     "the reserve's fallback (no other engine): " if stay else "kept off the supervisor's reserve: ")
            line = (f"{cause}{n} parked work thread{'s' if n != 1 else ''} "
                    + (("starts again where it is" if n == 1 else "start again where they are") if stay
                       else "starts again" if n == 1 else "start again")
                    + f", nothing for the user to do ({listed})")
    return [line] if line else []


def probe_codex() -> list[dict[str, Any]]:
    """One bounded app-server query. Never send a turn or read authentication files."""
    exe = agents.find_codex()
    if not exe or exe.lower().endswith((".cmd", ".bat")):
        return []
    with tempfile.TemporaryDirectory() as cwd, subprocess.Popen(
            [exe, "app-server"], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as proc:
        if not proc.stdin or not proc.stdout:
            proc.kill()
            return []
        timer = threading.Timer(12, proc.kill)
        timer.start()
        try:
            for i, method in enumerate(("initialize", "initialized", "account/rateLimits/read")):
                req: dict[str, Any] = {"method": method, "params": {}}
                if not i:
                    req["params"] = {"clientInfo": {"name": "board", "version": "1"}}
                if i != 1:
                    req["id"] = i
                print(json.dumps(req), file=proc.stdin, flush=True)
                if i != 1:
                    for line in proc.stdout:
                        msg = json.loads(line)
                        if msg.get("id") == i:
                            if i == 2:
                                return samples(msg)
                            break
        finally:
            timer.cancel()
            # Let the server exit on EOF before killing its Windows launcher.
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
    return []


def probe_agy() -> list[dict[str, Any]]:
    exe = config.agy_command()
    if not exe or exe.lower().endswith((".cmd", ".bat")):
        return []
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run([exe, "usage", "--json"], cwd=cwd, capture_output=True, timeout=12, check=True)
    return agy_samples(json.loads(result.stdout))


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
        fraction = _num(row.get("remaining_fraction", row.get("remainingFraction")))
        name = row.get("name") or row.get("model_group") or row.get("modelGroup")
        if fraction is None and _num(row.get("remaining_percent")) is not None:
            fraction = float(row["remaining_percent"]) / 100
        if fraction is not None and 0 <= fraction <= 1 and name:
            got.append({"window": str(name)[:100], "used": round(100 * (1 - fraction), 5),
                        "resets": _epoch(row.get("reset_time") or row.get("resetTime"))})
    return got


def probe_openrouter() -> list[dict[str, Any]]:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key or continuity.settings().get("probe_openrouter") is not True:
        return []
    req = urllib.request.Request("https://openrouter.ai/api/v1/key")
    req.add_unredirected_header("Authorization", "Bearer " + key)
    with urllib.request.urlopen(req, timeout=10) as response:  # noqa: S310 - fixed HTTPS endpoint
        data = json.loads(response.read(262144))["data"]
    limit, left = _num(data.get("limit")), _num(data.get("limit_remaining"))
    if limit is None or limit <= 0 or left is None:
        return []
    return [{"window": "openrouter", "used": 100 * (1 - max(0, left) / limit), "basis": "metered_usd_confirmed",
             "remainingUsd": left, "limitUsd": limit, "resets": _epoch(data.get("limit_reset"))}]


def probe_claude() -> list[dict[str, Any]]:
    """One read-only turn in an empty folder, collecting only its reported quota windows."""
    from . import usage
    from .engines.claude import ENGINE

    if ENGINE.missing():
        raise ValueError("Claude is unavailable")
    model = agents.claude_spelled(config.per_kind("models", "summary", "")) or "claude-haiku-5-5"
    args = ENGINE.summary_args(config.claude_in(model), "low")
    args[args.index("--output-format") + 1] = "stream-json"
    args.append("--verbose")
    facts = usage.facts_of(args)
    with tempfile.TemporaryDirectory() as cwd:
        call = usage.record_call("probe", facts, cwd)
        try:
            proc = subprocess.run(args, cwd=cwd, input="Reply with the single word OK.", capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=20, check=True,
                                  env=config.clean_env(strip_session=True))
            report: dict[str, Any] = {}
            measured: dict[str, dict[str, Any]] = {}
            for line in proc.stdout.splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                for row in samples(ev):
                    measured[row["window"]] = row
                if isinstance(ev, dict) and ev.get("type") == "result":
                    report = ev
            spent = usage.TokenCount(fresh=True)
            spent.see(report)
            if spent.fields().get("use"):
                usage.record_call_use("probe", facts, spent, call_id=call)
            if report.get("is_error") or report.get("subtype") != "success" or not report.get("result"):
                raise ValueError("Claude did not answer the reset check")
            if not spent.fields().get("use"):
                usage.record_call_end(call, "probe", facts, outcome="empty")
        except Exception as exc:
            usage.record_call_end(call, "probe", facts, reason=type(exc).__name__)
            raise
    return list(measured.values())


_health: dict[str, dict[str, Any]] = {}
RETRY_SECS = (60, 300, 900)   # waits after one, two, three or more failed probes in a row
REFRESH_LEAD_SECS = 120       # a watched reading is refreshed this long before it turns stale: more than one probe round
WATCH_MARGIN_PCT = 15         # a running account only probes can read is kept fresh from this far below Yellow


def _watched(engine: str, now: float, settings: dict[str, Any]) -> bool:
    """Whether a Codex, Antigravity or OpenRouter account must stay fresh between calm probes: it has a running thread
    and is Yellow or Red, or is read only by probes (no run reports its usage) and within WATCH_MARGIN_PCT of Yellow
    (a Red handover needs a fresh reading); or, with prefer_expiring_quota, it is Green with all its windows resetting
    within burn_before_reset_hours (burnSoon needs fresh readings). Under the lock."""
    acc = continuity.account(engine)
    current = windows(engine, now)
    y, r = thresholds()
    lv = _level(acc, current, y, r, hold=True)
    climbing = bool(current) and all(row.get("source") == "probe" for row in current.values()) and max(
        _num(row.get("used")) or 0.0 for row in current.values()) >= y - WATCH_MARGIN_PCT
    if (lv != "green" or climbing) and _active(acc):
        return True
    if lv != "green" or settings.get("prefer_expiring_quota") is not True:
        return False
    full = _reset_facts(acc, now, settings, current, lv)["fullResetHours"]
    return full is not None and 0 < full <= reset_schedule.burn_hours(settings)


def _cadence(engine: str, now: float, settings: dict[str, Any], health: dict[str, Any]) -> tuple[bool, bool, float]:
    """(near a reset, watched, seconds from the last probe to the next one): probe_minutes after a probe that worked, a
    minute for a watched account, the retry wait after failures (idle Claude, a paid turn, always waits probe_minutes),
    and at most reset_probe_minutes inside a reset window. Worked out again on every tick, so a reset window that opens
    during a long wait shortens it. Under the lock."""
    live = reset_schedule.reported_resets(_readings(continuity.account(engine)))
    near = reset_schedule.in_reset_window(engine, now, settings=settings, live=live)
    watch = engine != engines.CLAUDE and _watched(engine, now, settings)
    failures = int(health.get("consecutiveFailures") or 0)
    wait: float
    if failures and engine != engines.CLAUDE:
        wait = RETRY_SECS[min(failures, len(RETRY_SECS)) - 1]
    elif watch:
        wait = RETRY_SECS[0]
    else:
        wait = (reset_schedule.probe_minutes(settings) or reset_schedule.PROBE_MINUTES) * 60
    return near, watch, min(wait, reset_schedule.near_probe_minutes(settings) * 60) if near else wait


def _claude_due(now: float, since: float, settings: dict[str, Any], live: dict[str, float], y: float, r: float) -> bool:
    """Whether idle Claude is worth a check (a paid turn) besides a passed Yellow or Red window: a stale Yellow or Red
    reading inside a scheduled reset window (a reported reset alone waits until it has passed), or, with
    prefer_expiring_quota and at most once per probe_minutes, stale readings that would make burnSoon once refreshed.
    Green or unread, it is left alone. Under the lock."""
    current = windows(engines.CLAUDE, now)
    stale = [row for row in current.values() if row["stale"]]
    if any(_window_rank(row, y, r) for row in stale):
        return reset_schedule.in_reset_window(engines.CLAUDE, now, settings=settings, live=live, include_live=False)
    calm = (reset_schedule.probe_minutes(settings) or reset_schedule.PROBE_MINUTES) * 60
    if not stale or settings.get("prefer_expiring_quota") is not True or since < calm:
        return False
    fresh = {name: dict(row, stale=False) for name, row in current.items()}
    return bool(_reset_facts(engines.CLAUDE, now, settings, fresh, _level(engines.CLAUDE, fresh, y, r))["burnSoon"])


def tick(now: float | None = None) -> None:
    """Single flight via orch.dispatch_watches. Never perform I/O under store.lock.

    Away from resets, Codex, Antigravity and OpenRouter are read at most every probe_minutes and only while no fresh
    reading exists; a stale Yellow or Red reading keeps its level for routing meanwhile (windows(), HOLD_SECS). Watched
    accounts (_watched) are refreshed just before their readings turn stale instead. Inside a reset window they are read
    every reset_probe_minutes. Idle Claude is checked only for passed Yellow/Red windows, stale Yellow/Red readings
    around a scheduled reset, or a likely burnSoon (_claude_due). Failed probes wait one, five, then fifteen minutes
    (_cadence)."""
    settings = continuity.settings()
    if not on() or settings.get("quota_probes") is False:
        return
    near_every = reset_schedule.near_probe_minutes(settings)
    for engine, probe in ((engines.CLAUDE, probe_claude), (engines.CODEX, probe_codex),
                          (engines.ANTIGRAVITY, probe_agy), (engines.PI, probe_openrouter)):
        if engine == engines.PI and settings.get("probe_openrouter") is not True:
            continue
        now_s = time.time() if now is None else now
        with store.lock:
            before = dict(_readings(engine))
            live = reset_schedule.reported_resets(before)
            last = _health.get(engine, {})
            near, watch, wait = _cadence(engine, now_s, settings, last)
            since = now_s - last["lastProbeAt"] if "lastProbeAt" in last else math.inf
            if since < wait:
                continue
            expired = {}
            if engine == engines.CLAUDE:
                if (settings.get("probe_claude") is False or _active(engine)
                        or continuity.is_out(engine, continuity._stamp(now_s))):
                    continue
                y, r = thresholds()
                expired = {name: row for name, row in before.items() if isinstance(row, dict)
                           and 0 < _epoch(row.get("resets")) <= now_s and _window_rank(row, y, r)}
                if not expired and not _claude_due(now_s, since, settings, live, y, r):
                    continue
            else:
                current = windows(engine, now_s + (REFRESH_LEAD_SECS if watch else 0))
                fresh = bool(current) and all(not row["stale"] for row in current.values())
                if fresh and not (near and since >= near_every * 60):
                    continue                       # fresh readings: nothing to read yet
            attempt = {"lastProbeAt": now_s}
            _health[engine] = {**last, **attempt}
        try:
            got = probe()
            if not got and engine != engines.CLAUDE:
                raise ValueError("no usage windows")
            with store.lock:
                latest = _readings(engine)
                # Passive telemetry recorded during a probe takes precedence for that window.
                measured = [row for row in got if latest.get(row["window"]) is before.get(row["window"])]
                retired = [name for name, row in expired.items() if latest.get(name) is row]
                for name in retired:
                    del latest[name]
                record(engine, measured, "probe")
                _health[engine] = {**attempt, "consecutiveFailures": 0}
            if measured or retired:
                store.save_and_push()
        except Exception as exc:
            with store.lock:
                _health[engine] = {**attempt, "lastError": type(exc).__name__,
                                   "consecutiveFailures": last.get("consecutiveFailures", 0) + 1}
    if pool_cycling(settings):
        wake_parked_work(now)                 # a probe that read a reset: parked work goes on within this round


def view() -> dict[str, Any]:
    """GET /api/quota: per account, its level and the windows that still count."""
    settings = continuity.settings()
    y, r = thresholds()
    now = time.time()
    stamp = continuity._stamp(now)
    with store.lock:
        accs = (set(store.state.get("quota") or {}) | set(store.state.get("accounts") or {})
                | reset_schedule.accounts(settings, agents.ENGINES))
        out = {}
        for account in sorted(accs):
            current = windows(account, now)
            lv = "out" if continuity.is_out(account, stamp) else _level(account, current, y, r, hold=True)
            out[account] = {"level": lv, "windows": current, **_reset_facts(account, now, settings, current, lv)}
        # retryAt: the earliest next probe as of now; a reset window that opened since the last attempt shortens it.
        health = {engine: dict(h, retryAt=h["lastProbeAt"] + _cadence(engine, now, settings, h)[2])
                  if "lastProbeAt" in h else dict(h) for engine, h in _health.items()}
        parked = sum(1 for tid, t in store.state["threads"].items() if waiting_for_reset(tid, t))
    return {"yellow": y, "red": r, "enforce": on(), "accounts": out, "probes": health,
            "resetScheduleProblem": reset_schedule.problem(settings, agents.ENGINES), **cycling_view(now, settings, parked)}


def cycling_view(now: float, settings: dict[str, Any], parked: int) -> dict[str, Any]:
    """GET /api/quota's build-pool part: the pool's levels, whether it is spent, the work parked for a reset, the
    soonest build reset and the supervisor reserve."""
    pool = build_pool(now=now, settings=settings, check_caps=False)
    sup = supervisor(settings)
    used = used_pct(sup, now, settings) if sup else None
    return {"poolCycling": pool_cycling(settings), "buildPool": {e: _rank_word(r) for e, r in pool.items()},
            "poolExhausted": exhausted(pool), "parkedWorkCount": parked,
            "nextBuildReset": next_build_reset(pool, now, settings),
            "supervisor": {"engine": sup, "reservePct": reserve_pct(settings), "usedPct": used,
                           "reserved": reserved(sup, now, settings), "allowWorkFallback": work_fallback(settings)}
            if sup else None}


def note() -> str:
    """For ORCH's notes: quota warnings and accounts with spare allowance close to a reset."""
    parts: list[str] = []
    quota = view()
    warnings = False
    for a, info in quota["accounts"].items():
        lv = info["level"]
        if lv == "green":
            if info["burnSoon"]:
                reset = "scheduled reset" if info["fullResetSource"] == "schedule" else "reported reset"
                parts.append(f"{a} green with {info['unusedPct']:.0f}% unused ({reset} in {info['fullResetHours']:.1f}h)")
            continue
        warnings = True
        if lv == "out":
            parts.append(f"{a} out until {continuity.back_at(a)}")
            continue
        current: dict[str, dict[str, Any]] = info["windows"]
        name, w = max(current.items(), key=lambda kv: _num(kv[1].get("used")) or 0.0)
        used = _num(w.get("used"))
        parts.append(f"{a} {lv}" + (f" ({used:.0f}% of {name}" if used is not None else f" ({name}")
                     + (f", resets {w['resets']})" if w.get("resets") else ")"))
    if quota["resetScheduleProblem"]:
        parts.append(f"part of continuity.reset_schedule is ignored ({quota['resetScheduleProblem']})")
    sup = quota.get("supervisor") or {}
    if sup.get("reserved") and quota["enforce"]:
        parts.append(f"{sup['engine']} is kept for supervision (at {sup['usedPct']:.0f}%, reserve "
                     f"{sup['reservePct']:.0f}%): new work and reviews go to the other engines")
    if quota.get("parkedWorkCount"):
        nxt = quota.get("nextBuildReset") or {}
        n = quota["parkedWorkCount"]
        parts.append(f"{n} work thread{'s' if n != 1 else ''} parked until a build subscription resets"
                     + (f" (next: {nxt['engine']} at {nxt['at']})" if nxt else "")
                     + "; the board wakes them by itself, nothing for the user")
    if not parts:
        return ""
    if not quota["enforce"]:
        parts.append("continuity routing is off")
    elif warnings:
        parts.append("new threads and reviews go to the next engine of the order; threads on a Red engine move at their next turn boundary")
    return "\n(board: subscription usage: " + "; ".join(parts) + ".)"
