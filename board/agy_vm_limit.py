"""Antigravity cloud VM daily limit: launches counted per Pacific day, the empirical limit and where work goes past it.

Antigravity Remote Agents run in a remote sandbox (a cloud VM) with a daily compute allowance of its own, apart from the
token windows (gemini-5h, gemini-weekly). The allowance resets at midnight America/Los_Angeles. Without a count the
board kept launching VMs into the refusal and retried blindly. This module keeps <data>/agy-vm-usage.json: each VM
launch of the Pacific day, whether the daily VM limit was hit, after how many launches (limitHitCount: the measured
limit, since the provider does not publish it), the last error and a short history of past days. decide_overflow says
where new Antigravity cloud work goes: cloud_agy, local_agy (only with RAM and disk headroom), cloud_fallback (the next
healthy cloud engine) or park_until_reset.

Two VM limits, both apart from token quota, are told apart by classify_vm_limit:
  daily_compute   the daily remote-sandbox compute allowance (AI credits do not lift it). It resets at 00:00 Pacific
                  (09:00 CET in winter): limitHit holds until then.
  concurrent_env  the cap on running environments ("reached its running-environment limit", 5 to 15 VMs). A finished or
                  cancelled turn keeps its environment until it is cleaned up. It frees as soon as one is, so it holds
                  only for a short cooldown (concurrentRetryAt), never until midnight.

Standard library (and the pure engine table) only at module level: board/runners/antigravity_cloud_runner.py loads it in a separate process (-I)
without the rest of the board, and passes the file path it got from the engine.
"""
import datetime as _dt
import json
import os
import pathlib
import re
import threading
import time
from contextlib import contextmanager, suppress
from typing import Any
from collections.abc import Iterable, Iterator, Mapping

from .engines.caps import AGY, ANTIGRAVITY, CLAUDE, CODEX

PACIFIC = "America/Los_Angeles"
FILE_NAME = "agy-vm-usage.json"
HISTORY_DAYS = 14
POLICIES = ("auto", "local_agy", "cloud_fallback", "park")
TARGETS = ("cloud_agy", "local_agy", "cloud_fallback", "park_until_reset", "retry_after_cooldown")
DAILY, CONCURRENT = "daily_compute", "concurrent_env"
CONCURRENT_COOLDOWN_S = 10 * 60        # a running-environment refusal holds this long, then a launch is tried again
DEFAULT_FALLBACKS = (CLAUDE, CODEX)
DEFAULT_LOCAL_MIN_FREE_MB = 4096
SETTINGS_KEY = "agy_cloud_vm"          # board-settings.json: {"vm_daily_limit", "overflow_policy", "fallbacks", "local_min_free_mb"}
ERROR_CHARS = 600
LOCK_WAIT_S = 5.0
LOCK_STALE_S = 30.0

_lock = threading.Lock()

# A VM term next to a daily/allowance limit. Token windows (5h, weekly, tokens, rate limits) carry no VM term.
_VM = r"(?:cloud[- ]?vms?|vms?|virtual[- ]machines?|remote[- ]?sandbox(?:es)?|sandbox(?:es)?|compute)"
_LIMIT = r"(?:limit|quota|allowance|cap)"
_DAILY = r"(?:daily|per[- ]day|today|24[- ]?h(?:ours?)?)"
_VM_PATTERNS = [
    re.compile(rf"\b{_DAILY}\b[^.\n]{{0,80}}\b{_VM}\b[^.\n]{{0,80}}\b{_LIMIT}", re.I),
    re.compile(rf"\b{_VM}\b[^.\n]{{0,80}}\b{_DAILY}\b[^.\n]{{0,80}}\b{_LIMIT}", re.I),
    re.compile(rf"\b{_VM}\b[^.\n]{{0,40}}\b(?:time|hours?|minutes?|usage)\b[^.\n]{{0,20}}\ballowance\b", re.I),
    re.compile(rf"\b{_VM}\b[^.\n]{{0,60}}\b{_LIMIT}\b[^.\n]{{0,60}}\b(?:reached|exceeded|exhausted|used up)\b[^.\n]{{0,60}}\b{_DAILY}\b", re.I),
]
_CONCURRENT = re.compile(
    r"running[- ]environments?[- ]limit|\b(?:concurrent|simultaneous|parallel)\b[^.\n]{0,40}\b(?:environments?|vms?|sandbox(?:es)?)\b"
    r"[^.\n]{0,40}\b(?:limit|cap|quota)|\btoo many (?:running|active|concurrent) (?:environments|vms|sandboxes|remote agents)", re.I)
_TOKEN_WORDS = re.compile(r"\btokens?\b|\b5[- ]?h(?:our)?s?\b|\bweekly\b|\brate[- ]?limit", re.I)
_STRONG_VM = re.compile(r"\b(?:cloud[- ]?vms?|vms?|virtual[- ]machines?|remote[- ]?sandbox(?:es)?)\b", re.I)


# ---- the Pacific day ----------------------------------------------------------------------------------------------------

def _tz() -> _dt.tzinfo:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(PACIFIC)
    except Exception:                                        # no tz database: standard time, never a wrong DST guess later
        return _dt.timezone(_dt.timedelta(hours=-8), "PST")


def _now(now: float | None) -> float:
    return time.time() if now is None else float(now)


def pacific_day(now: float | None = None) -> str:
    """Today's date in America/Los_Angeles, YYYY-MM-DD."""
    return _dt.datetime.fromtimestamp(_now(now), _tz()).date().isoformat()


def next_reset(now: float | None = None) -> float:
    """Epoch seconds of the next 00:00 America/Los_Angeles. US clocks change at 02:00, so midnight always exists once."""
    tz = _tz()
    local = _dt.datetime.fromtimestamp(_now(now), tz)
    midnight = _dt.datetime.combine(local.date() + _dt.timedelta(days=1), _dt.time(0), tzinfo=tz)
    return midnight.timestamp()


def iso(epoch: float) -> str:
    return _dt.datetime.fromtimestamp(epoch, _dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def reset_info(now: float | None = None) -> dict[str, Any]:
    at = next_reset(now)
    return {"pacificDay": pacific_day(now), "resetAt": iso(at), "resetEpoch": int(at)}


# ---- the file -----------------------------------------------------------------------------------------------------------

def usage_file() -> pathlib.Path:
    from . import config
    return config.DATA / FILE_NAME


def _path(path: str | os.PathLike[str] | None) -> pathlib.Path:
    return pathlib.Path(path) if path is not None else usage_file()


CONCURRENT_FIELDS = ("concurrentHitAt", "concurrentRetryEpoch", "concurrentHitCount", "lastConcurrentError")


def _blank(day: str) -> dict[str, Any]:
    return {"day": day, "launches": 0, "limitHit": False, "limitHitAt": None, "limitHitCount": None,
            "lastError": "", "history": [], "concurrentHitAt": None, "concurrentRetryEpoch": None,
            "concurrentHitCount": 0, "lastConcurrentError": ""}


def _read(p: pathlib.Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _clean(raw: Mapping[str, Any] | None, day: str) -> dict[str, Any]:
    """A well-formed state from whatever the file held; a past day rolls into the history."""
    if not raw:
        return _blank(day)
    history = [h for h in raw.get("history") or [] if isinstance(h, dict) and isinstance(h.get("day"), str)]
    state = {"day": str(raw.get("day") or day), "launches": _int(raw.get("launches")) or 0,
             "limitHit": raw.get("limitHit") is True, "limitHitAt": raw.get("limitHitAt") if isinstance(raw.get("limitHitAt"), str) else None,
             "limitHitCount": _int(raw.get("limitHitCount")), "lastError": str(raw.get("lastError") or "")[:ERROR_CHARS],
             "history": history[-HISTORY_DAYS:],
             "concurrentHitAt": raw.get("concurrentHitAt") if isinstance(raw.get("concurrentHitAt"), str) else None,
             "concurrentRetryEpoch": _int(raw.get("concurrentRetryEpoch")),
             "concurrentHitCount": _int(raw.get("concurrentHitCount")) or 0,
             "lastConcurrentError": str(raw.get("lastConcurrentError") or "")[:ERROR_CHARS]}
    if state["day"] != day:
        past = {"day": state["day"], "launches": state["launches"], "limitHit": state["limitHit"],
                "limitHitCount": state["limitHitCount"]}
        # the running-environment cap is not a daily allowance: its cooldown carries over midnight, its count does not
        state = {**_blank(day), "history": [*[h for h in history if h.get("day") != past["day"]], past][-HISTORY_DAYS:],
                 **{k: state[k] for k in CONCURRENT_FIELDS if k != "concurrentHitCount"}}
    return state


@contextmanager
def _file_lock(p: pathlib.Path) -> Iterator[None]:
    """One writer at a time across the board and its runner processes: an exclusive lock file, broken when stale."""
    lock = p.with_name(p.name + ".lock")
    end = time.monotonic() + LOCK_WAIT_S
    fd = None
    while fd is None:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > LOCK_STALE_S:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            if time.monotonic() > end:
                raise TimeoutError(f"{lock.name} is held") from None
            time.sleep(0.02)
    try:
        yield
    finally:
        os.close(fd)
        try:
            lock.unlink()
        except OSError:
            pass


def _write(p: pathlib.Path, state: Mapping[str, Any]) -> None:
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _decorate(state: dict[str, Any], now: float) -> dict[str, Any]:
    info = reset_info(now)
    measured = [h["limitHitCount"] for h in state["history"] if _int(h.get("limitHitCount")) is not None]
    if state["limitHitCount"] is not None:
        measured.append(state["limitHitCount"])
    retry = state.get("concurrentRetryEpoch")
    active = retry is not None and now < retry
    return {**state, "pacificDay": info["pacificDay"], "resetAt": info["resetAt"], "resetEpoch": info["resetEpoch"],
            "empiricalLimit": measured[-1] if measured else None, "concurrentLimitHit": active,
            "concurrentRetryAt": iso(retry) if retry is not None else None,
            "limitKind": DAILY if state["limitHit"] else CONCURRENT if active else ""}


def load(now: float | None = None, path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """The state for the current Pacific day. Read only: a missing file is a fresh day and nothing is written."""
    t = _now(now)
    return _decorate(_clean(_read(_path(path)), pacific_day(t)), t)


def _update(change: Any, now: float | None, path: str | os.PathLike[str] | None) -> dict[str, Any]:
    t = _now(now)
    p = _path(path)
    with _lock:
        p.parent.mkdir(parents=True, exist_ok=True)
        with _file_lock(p):
            state = _clean(_read(p), pacific_day(t))
            change(state, t)
            _write(p, state)
    return _decorate(state, t)


def record_launch(now: float | None = None, path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """One Antigravity cloud VM launched today."""
    def change(state: dict[str, Any], _t: float) -> None:
        state["launches"] += 1
    return _update(change, now, path)


def record_limit_hit(error: str = "", now: float | None = None, path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """The daily VM limit refused a launch: the day's launch count so far is the measured limit."""
    def change(state: dict[str, Any], t: float) -> None:
        if not state["limitHit"]:
            state["limitHit"], state["limitHitAt"], state["limitHitCount"] = True, iso(t), state["launches"]
        state["lastError"] = " ".join(str(error).split())[:ERROR_CHARS]
    return _update(change, now, path)


def record_concurrent_hit(error: str = "", now: float | None = None, path: str | os.PathLike[str] | None = None,
                          cooldown_s: float = CONCURRENT_COOLDOWN_S) -> dict[str, Any]:
    """The running-environment cap refused a launch: hold new cloud VMs for a short cooldown, not until midnight."""
    def change(state: dict[str, Any], t: float) -> None:
        state["concurrentHitAt"] = iso(t)
        state["concurrentRetryEpoch"] = int(t + max(0.0, float(cooldown_s)))
        state["concurrentHitCount"] += 1
        state["lastConcurrentError"] = " ".join(str(error).split())[:ERROR_CHARS]
    return _update(change, now, path)


def classify_vm_limit(text: str) -> str:
    """daily_compute (remote sandbox / daily compute / VM time allowance), concurrent_env (the running-environment
    cap) or "" (anything else, token quota included)."""
    if not text:
        return ""
    s = str(text)
    if _CONCURRENT.search(s):
        return CONCURRENT
    if not any(p.search(s) for p in _VM_PATTERNS):
        return ""
    return "" if _TOKEN_WORDS.search(s) and not _STRONG_VM.search(s) else DAILY


def is_vm_limit_error(text: str) -> bool:
    """True for the daily cloud VM compute limit only; the running-environment cap and token quota are False."""
    return classify_vm_limit(text) == DAILY


def record_error(text: str, now: float | None = None, path: str | os.PathLike[str] | None = None) -> dict[str, Any] | None:
    """Record the error as the VM limit it is; None when it is neither."""
    kind = classify_vm_limit(text)
    if kind == DAILY:
        return record_limit_hit(text, now, path)
    if kind == CONCURRENT:
        return record_concurrent_hit(text, now, path)
    return None


# ---- where work goes ----------------------------------------------------------------------------------------------------

def host_health(min_free_mb: int = DEFAULT_LOCAL_MIN_FREE_MB) -> dict[str, Any]:
    """RAM headroom and disk pressure of this host. Anything unreadable counts as unsafe."""
    out: dict[str, Any] = {"ramOk": False, "diskOk": False, "availableMb": None, "diskLevel": "unknown"}
    with suppress(Exception):
        from . import hostmem
        mb = hostmem.available_mb()
        out["availableMb"] = mb
        out["ramOk"] = mb is not None and mb >= int(min_free_mb)
    with suppress(Exception):
        from . import storage
        level = str(storage.health_summary().get("level") or "unknown")
        out["diskLevel"] = level
        out["diskOk"] = level == "ok"
    return out


def healthy_fallbacks(candidates: Iterable[str], accounts: Mapping[str, Any] | None = None) -> list[str]:
    """Cloud engines in the order given, without Antigravity and without one whose quota account is red or out."""
    out: list[str] = []
    for engine in candidates:
        name = str(engine or "").strip().lower()
        if not name or name in out or name in (ANTIGRAVITY, AGY, "gemini"):
            continue
        spent = any(isinstance(a, Mapping) and str(a.get("level")) in ("red", "out")
                    for key, a in (accounts or {}).items() if key == name or str(key).startswith(name + "-"))
        if not spent:
            out.append(name)
    return out


def _limit(value: Any) -> int | None:
    n = _int(value)
    return n if n else None


def decide_overflow(state: Mapping[str, Any], *, vm_daily_limit: int | None = None, policy: str = "auto",
                    host: Mapping[str, Any] | None = None, fallbacks: Iterable[str] = (),
                    now: float | None = None) -> dict[str, Any]:
    """Where new Antigravity cloud work goes. Deterministic in its inputs:
    cloud_agy        under the operator's limit (vm_daily_limit), the daily limit not hit today and no running-environment
                     cooldown in force;
    local_agy        past it, and the host has RAM headroom AND no disk pressure (unknown health is unsafe);
    cloud_fallback   past it, to the first healthy engine in fallbacks (claude, then codex);
    park_until_reset past the daily limit with nowhere to go, or policy park: until the next midnight Pacific;
    retry_after_cooldown  the running-environment cap with nowhere to go, or policy park: until concurrentRetryAt
                     (resetAt in the result), never until midnight."""
    t = _now(now)
    reset = reset_info(t)
    policy = policy if policy in POLICIES else "auto"
    launches = _int(state.get("launches")) or 0
    limit = _limit(vm_daily_limit)
    hit = state.get("limitHit") is True
    daily = hit or (limit is not None and launches >= limit)
    retry = _int(state.get("concurrentRetryEpoch"))
    concurrent = not daily and retry is not None and t < retry
    reached = daily or concurrent
    base = {"limitReached": reached, "limitKind": DAILY if daily else CONCURRENT if concurrent else "",
            "launches": launches, "vmDailyLimit": limit, "policy": policy,
            "resetAt": reset["resetAt"], "resetEpoch": reset["resetEpoch"], "engine": None}
    if not reached:
        return {**base, "target": "cloud_agy", "engine": ANTIGRAVITY, "reason": "under the daily cloud VM limit"}
    if concurrent:
        why = ("the running-environment cap is reached (finished or cancelled Antigravity environments count until "
               "they are cleaned up)")
        base = {**base, "resetAt": iso(retry), "resetEpoch": retry}       # type: ignore[arg-type]
    else:
        why = "the daily cloud VM limit was hit" if hit else f"{launches} of {limit} daily cloud VM launches used"
    safe = bool(host) and host.get("ramOk") is True and host.get("diskOk") is True   # type: ignore[union-attr]
    engines = healthy_fallbacks(fallbacks)
    order = {"auto": ("local_agy", "cloud_fallback"), "local_agy": ("local_agy", "cloud_fallback"),
             "cloud_fallback": ("cloud_fallback", "local_agy"), "park": ()}[policy]
    for target in order:
        if target == "local_agy" and safe:
            return {**base, "target": "local_agy", "engine": ANTIGRAVITY, "reason": why + "; this host has RAM and disk headroom"}
        if target == "cloud_fallback" and engines:
            return {**base, "target": "cloud_fallback", "engine": engines[0], "reason": why + f"; moving to {engines[0]} in the cloud"}
    tail = "; policy park" if policy == "park" else "; no safe local host and no healthy cloud engine"
    if concurrent:
        return {**base, "target": "retry_after_cooldown",
                "reason": why + tail + f"; a cloud launch is tried again after {base['resetAt']}"}
    return {**base, "target": "park_until_reset", "reason": why + tail + f"; parked until {reset['resetAt']}"}


def operator_settings(raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The operator's choices from board-settings.json's agy_cloud_vm, each checked, with defaults."""
    if raw is None:
        try:
            from . import config
            raw = config.setting(SETTINGS_KEY, {}) or {}
        except Exception:
            raw = {}
    raw = raw if isinstance(raw, Mapping) else {}
    fallbacks = raw.get("fallbacks")
    fb = [str(f) for f in fallbacks if isinstance(f, str)] if isinstance(fallbacks, list) else list(DEFAULT_FALLBACKS)
    policy = raw.get("overflow_policy")
    return {"vm_daily_limit": _limit(raw.get("vm_daily_limit")),
            "overflow_policy": policy if policy in POLICIES else "auto",
            "fallbacks": fb,
            "local_min_free_mb": _int(raw.get("local_min_free_mb")) or DEFAULT_LOCAL_MIN_FREE_MB}


def decide(now: float | None = None, path: str | os.PathLike[str] | None = None,
           accounts: Mapping[str, Any] | None = None, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """decide_overflow with today's state, the operator's settings and this host's health. Host health is read only
    when the limit is reached, so a normal launch costs no disk or memory probe."""
    t = _now(now)
    state = load(t, path)
    opts = operator_settings(settings)
    common = {"vm_daily_limit": opts["vm_daily_limit"], "policy": opts["overflow_policy"],
              "fallbacks": healthy_fallbacks(opts["fallbacks"], accounts), "now": t}
    first = decide_overflow(state, **common)
    if first["target"] == "cloud_agy":
        return first
    return decide_overflow(state, host=host_health(opts["local_min_free_mb"]), **common)


def refusal(decision: Mapping[str, Any]) -> str:
    """The run's error text when a new Antigravity cloud VM must not launch."""
    where = {"local_agy": "run it with local Antigravity on this host",
             "cloud_fallback": f"move it to {decision.get('engine')} in the cloud",
             "park_until_reset": "it waits for the reset",
             "retry_after_cooldown": "it waits for the cooldown"}.get(str(decision.get("target")), "it waits for the reset")
    if decision.get("limitKind") == CONCURRENT:
        return (f"Antigravity cloud running-environment limit: {decision.get('reason')}. No new cloud VM is launched; "
                f"{where}. Clean up finished or cancelled Antigravity environments to free one; a launch is tried "
                f"again after {decision.get('resetAt')}.")
    return (f"Antigravity cloud VM daily limit: {decision.get('reason')}. No new cloud VM is launched; {where}. "
            f"The allowance resets at midnight Pacific ({decision.get('resetAt')}).")


def view(now: float | None = None, path: str | os.PathLike[str] | None = None,
         accounts: Mapping[str, Any] | None = None, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """GET /api/quota's agyCloudVm: today's launches, the measured limit, the overflow target and the next reset."""
    t = _now(now)
    state = load(t, path)
    d = decide(t, path, accounts, settings)
    return {"pacificDay": state["pacificDay"], "launches": state["launches"], "limitHit": state["limitHit"],
            "limitHitAt": state["limitHitAt"], "limitHitCount": state["limitHitCount"],
            "empiricalLimit": state["empiricalLimit"], "vmDailyLimit": d["vmDailyLimit"], "policy": d["policy"],
            "resetAt": state["resetAt"], "resetEpoch": state["resetEpoch"], "lastError": state["lastError"],
            "overflowTarget": d["target"], "overflowEngine": d["engine"], "overflowReason": d["reason"],
            "limitKind": d["limitKind"], "concurrentLimitHit": state["concurrentLimitHit"],
            "concurrentHitAt": state["concurrentHitAt"], "concurrentRetryAt": state["concurrentRetryAt"],
            "concurrentHitCount": state["concurrentHitCount"], "lastConcurrentError": state["lastConcurrentError"],
            "history": state["history"]}
