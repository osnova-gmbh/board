"""Supervisor handover: when the engine that runs the supervisor is almost out of quota, the supervisor duties move to
the next healthy engine of the user's supervisor order, once, with a brief that seeds the next supervisor.

  supervisor_order(settings)       the engines, in order, that may supervise: "continuity.order.supervisor", else
                                   "continuity.supervisor_order", else the plain "continuity.order" (a list, or its
                                   "orch" then "work" list)
  handover_threshold_pct(settings) hand over at or below this much remaining quota ("supervisor_handover_pct",
                                   default 5.0, clamped to 0..50; 0 turns the handover off)
  handover_lock_hours(settings)    after a handover no second one fires for this many hours
                                   ("supervisor_handover_lock_hours", default 6.0), so paired heartbeats fire once
  evaluate_handover(...)           the pure decision: HandoverDecision(trigger, from_engine, to_engine, reason, ...)
  record_handover(...)             the lock state to persist after a handover fired
  read_lock_state / write_lock_state   the lock state in <data>/supervisor-handover-state.json (atomic write)
  render_handover_brief(...)       a deterministic Markdown brief for the next supervisor

Settings (board-settings.json), all optional:
  "continuity": {"order": {"supervisor": [<first>, <second>, <third>]},
                 "supervisor_handover_pct": 5.0, "supervisor_handover_lock_hours": 6.0}

The module has no board imports: callers pass the settings mapping, the quota readings and the data folder."""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import pathlib
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

STATE_FILE = "supervisor-handover-state.json"
DEFAULT_THRESHOLD_PCT = 5.0
MAX_THRESHOLD_PCT = 50.0
DEFAULT_LOCK_HOURS = 6.0
MAX_LOCK_HOURS = 8760.0
MIN_TIMESTAMP = 0.0
MAX_TIMESTAMP = 253402300799.0

Now = float | _dt.datetime | None


@dataclass(frozen=True)
class HandoverDecision:
    trigger: bool
    from_engine: str
    to_engine: str | None
    reason: str
    remaining_pct: float | None
    next_allowed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_QUOTA_KEYS = ("weekly", "week", "7d", "5h", "five_hour", "remaining_pct")
_WEEKLY_TOKENS = ("week", "7d", "seven_day", "10080")
_SHORT_TOKENS = ("5h", "five_hour", "300m")


# ---------------------------------------------------------------- settings

def _continuity(settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    c = (settings or {}).get("continuity")
    return c if isinstance(c, Mapping) else {}


def _handover_section(settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    sec = (settings or {}).get("supervisor_handover")
    if isinstance(sec, Mapping):
        return sec
    c_sec = _continuity(settings).get("supervisor_handover")
    return c_sec if isinstance(c_sec, Mapping) else {}


def handover_enabled(settings: Mapping[str, Any] | None) -> bool:
    """Opt-in gate for automatic watch-loop handovers (supervisor_handover.enabled; default False)."""
    return _handover_section(settings).get("enabled") is True


def _engines(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for e in value:
        name = str(e).strip().lower() if isinstance(e, str) else ""
        if name and name not in out:
            out.append(name)
    return out


def supervisor_order(settings: Mapping[str, Any] | None) -> list[str]:
    """The supervisor order; the general continuity order when no supervisor order is set."""
    c = _continuity(settings)
    order = c.get("order")
    if isinstance(order, Mapping):
        found = _engines(order.get("supervisor"))
        if found:
            return found
    found = _engines(c.get("supervisor_order"))
    if found:
        return found
    found = _engines(_handover_section(settings).get("order"))
    if found:
        return found
    if isinstance(order, (list, tuple)):
        return _engines(order)
    if isinstance(order, Mapping):
        return _engines(order.get("orch")) or _engines(order.get("work"))
    return []


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _number(settings: Mapping[str, Any] | None, key: str, default: float, *, section_key: str = "") -> float:
    sources: list[tuple[Mapping[str, Any], str]] = [
        (_continuity(settings), key),
        (settings or {}, key),
    ]
    sec = _handover_section(settings)
    if sec:
        sources.append((sec, key))
        if section_key:
            sources.append((sec, section_key))
    for source, lookup in sources:
        if lookup in source:
            raw = source[lookup]
            if isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError, OverflowError):
                return default
            return value if math.isfinite(value) else default
    return default


def handover_threshold_pct(settings: Mapping[str, Any] | None) -> float:
    value = _number(settings, "supervisor_handover_pct", DEFAULT_THRESHOLD_PCT, section_key="threshold_pct")
    return min(MAX_THRESHOLD_PCT, max(0.0, value))


def handover_lock_hours(settings: Mapping[str, Any] | None) -> float:
    value = _number(settings, "supervisor_handover_lock_hours", DEFAULT_LOCK_HOURS, section_key="lock_hours")
    return min(MAX_LOCK_HOURS, max(0.0, value))


def handover_config(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """Effective supervisor handover configuration summary."""
    return {
        "enabled": handover_enabled(settings),
        "threshold_pct": handover_threshold_pct(settings),
        "lock_hours": handover_lock_hours(settings),
        "order": supervisor_order(settings),
    }


def resolve_active_engine(
    settings: Mapping[str, Any] | None,
    *,
    explicit: str = "",
    default_engine: str = "",
) -> str:
    """Resolve the active supervisor engine from explicit override, settings, default_engine, or supervisor order."""
    candidates: list[Any] = [
        explicit,
        _handover_section(settings).get("active_engine"),
        _continuity(settings).get("supervisor_engine"),
        default_engine,
    ]
    order = supervisor_order(settings)
    if order:
        candidates.append(order[0])
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            return cand.strip().lower()
    return ""


# ---------------------------------------------------------------- time and quota helpers

def _epoch(now: Now) -> float:
    if now is None:
        return _dt.datetime.now(_dt.UTC).timestamp()
    if isinstance(now, _dt.datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=_dt.UTC)
        try:
            secs = now.timestamp()
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("timestamp out of range") from exc
    else:
        parsed = _finite_float(now)
        if parsed is None:
            raise ValueError("timestamp must be a finite number")
        secs = parsed
    if not math.isfinite(secs) or not (MIN_TIMESTAMP <= secs <= MAX_TIMESTAMP):
        raise ValueError("timestamp out of range")
    return secs


def _iso(secs: float) -> str:
    if not math.isfinite(secs) or not (MIN_TIMESTAMP <= secs <= MAX_TIMESTAMP):
        raise ValueError("timestamp out of range")
    d = _dt.datetime(1970, 1, 1, tzinfo=_dt.UTC) + _dt.timedelta(seconds=secs)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp(stamp: Any) -> float | None:
    """Parse a bounded UTC timestamp (epoch int/float or ISO-8601 string), or None if invalid/out of range."""
    if isinstance(stamp, bool):
        return None
    if isinstance(stamp, (int, float)):
        finite = _finite_float(stamp)
        if finite is None or not (MIN_TIMESTAMP <= finite <= MAX_TIMESTAMP):
            return None
        return finite
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        d = _dt.datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.UTC)
    try:
        secs = d.timestamp()
    except (OverflowError, OSError, ValueError):
        return None
    if not math.isfinite(secs) or not (MIN_TIMESTAMP <= secs <= MAX_TIMESTAMP):
        return None
    return secs


_parse = parse_timestamp


def remaining_of(reading: Any) -> float | None:
    """A quota reading as one percentage: a finite number, or a dict whose "weekly" value counts (else "5h"/"five_hour")."""
    if isinstance(reading, bool):
        return None
    if isinstance(reading, (int, float)):
        return _finite_float(reading)
    if isinstance(reading, Mapping):
        for key in _QUOTA_KEYS:
            if key not in reading or reading[key] is None:
                continue
            return _finite_float(reading[key])
    return None


def _health(entry: Any) -> tuple[bool, float | None]:
    """(available, remaining %) of an available_engines entry: a bool, a finite number, or a dict.

    Non-finite (NaN/inf/-inf) or boolean quota values inside a dict are treated identically to
    bare non-finite readings: unavailable, never a healthy target.
    """
    if isinstance(entry, bool):
        return entry, None
    if isinstance(entry, (int, float)):
        val = _finite_float(entry)
        return (True, val) if val is not None else (False, None)
    if isinstance(entry, Mapping):
        up = entry.get("available", entry.get("healthy", True))
        if entry.get("exhausted") or entry.get("out"):
            up = False
        if not up:
            return False, None
        quota_raw = entry.get("remaining_pct")
        if quota_raw is None:
            quota_raw = entry.get("quota")
        if quota_raw is not None:
            parsed = remaining_of(quota_raw)
            return (True, parsed) if parsed is not None else (False, None)
        if any(entry.get(key) is not None for key in _QUOTA_KEYS):
            parsed = remaining_of(entry)
            return (True, parsed) if parsed is not None else (False, None)
        return True, None
    return False, None


def quotas_from_snapshot(snapshot: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Convert a live quota.snapshot() payload into available_engines health/remaining entries."""
    accounts = (snapshot or {}).get("accounts")
    if not isinstance(accounts, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for acc, info in accounts.items():
        name = str(acc).strip().lower()
        if not name or not isinstance(info, Mapping):
            continue
        level = str(info.get("level") or "").strip().lower()
        is_out = level == "out" or bool(info.get("out")) or bool(info.get("exhausted"))
        weekly_rems: list[float] = []
        short_rems: list[float] = []
        all_rems: list[float] = []
        windows = info.get("windows")
        if isinstance(windows, Mapping):
            for wname, winfo in windows.items():
                if not isinstance(winfo, Mapping):
                    continue
                used = _finite_float(winfo.get("used"))
                if used is None:
                    continue
                rem = max(0.0, min(100.0, 100.0 - used))
                all_rems.append(rem)
                wkey = str(wname).lower()
                if any(tok in wkey for tok in _WEEKLY_TOKENS):
                    weekly_rems.append(rem)
                elif any(tok in wkey for tok in _SHORT_TOKENS):
                    short_rems.append(rem)
        rem_pct: float | None = None
        if weekly_rems:
            rem_pct = min(weekly_rems)
        elif short_rems:
            rem_pct = min(short_rems)
        elif all_rems:
            rem_pct = min(all_rems)
        else:
            fallback = _finite_float(info.get("unusedPct"))
            if fallback is None:
                fallback = _finite_float(info.get("remaining_pct"))
            if fallback is not None:
                rem_pct = max(0.0, min(100.0, fallback))
        entry: dict[str, Any] = {"available": not is_out}
        if is_out:
            entry["exhausted"] = True
        if rem_pct is not None:
            entry["remaining_pct"] = round(rem_pct, 4)
        out[name] = entry
    return out


# ---------------------------------------------------------------- decision

def lock_active(lock_state: Mapping[str, Any] | None, now: Now = None) -> str | None:
    """The time the lock ends when a handover fired less than the lock hours ago, else None."""
    until = _parse((lock_state or {}).get("next_allowed_at"))
    if until is None or _epoch(now) >= until:
        return None
    return _iso(until)


def evaluate_handover(active_engine: str, remaining_pct: Any, settings: Mapping[str, Any] | None,
                      available_engines: Mapping[str, Any] | None = None,
                      lock_state: Mapping[str, Any] | None = None, now: Now = None) -> HandoverDecision:
    """Hand over only at or below the threshold, outside the lock, and to a healthy next engine of the order."""
    active = (active_engine or "").strip().lower()
    remaining = remaining_of(remaining_pct)
    threshold = handover_threshold_pct(settings)

    def no(reason: str, until: str | None = None) -> HandoverDecision:
        return HandoverDecision(False, active, None, reason, remaining, until)

    if threshold <= 0.0:
        return no("handover is off (threshold 0%)")
    if remaining is None:
        return no("no quota reading for the active supervisor engine")
    if remaining > threshold:
        return no(f"{remaining:g}% remaining is above the {threshold:g}% threshold")
    until = lock_active(lock_state, now)
    if until:
        return no(f"a handover already fired; the next one is allowed at {until}", until)
    order = supervisor_order(settings)
    if not order:
        return no("no supervisor order is configured")
    start = order.index(active) + 1 if active in order else 0
    candidates = order[start:] + order[:start]
    health = available_engines or {}
    skipped: list[str] = []
    for engine in candidates:
        if engine == active:
            continue
        up, quota = _health(health.get(engine, False))
        if not up:
            skipped.append(f"{engine} unavailable")
            continue
        if quota is not None and quota <= threshold:
            skipped.append(f"{engine} at {quota:g}%")
            continue
        why = f"{active} at {remaining:g}% remaining (threshold {threshold:g}%): hand over to {engine}"
        if skipped:
            why += f" (skipped: {', '.join(skipped)})"
        return HandoverDecision(True, active, engine, why, remaining, None)
    tail = f" ({', '.join(skipped)})" if skipped else ""
    return no(f"no healthy engine to hand over to{tail}")


def record_handover(decision: HandoverDecision, settings: Mapping[str, Any] | None = None,
                    now: Now = None, *, brief: str = "") -> dict[str, Any]:
    """The lock state to persist once a handover fired."""
    secs = _epoch(now)
    stamp = _iso(secs)
    next_secs = min(MAX_TIMESTAMP, max(MIN_TIMESTAMP, secs + handover_lock_hours(settings) * 3600.0))
    state: dict[str, Any] = {
        "last_fired_at": stamp,
        "last_triggered_at": stamp,
        "from_engine": decision.from_engine,
        "to_engine": decision.to_engine,
        "remaining_pct": decision.remaining_pct,
        "reason": decision.reason,
        "next_allowed_at": _iso(next_secs),
    }
    if brief:
        state["brief"] = brief
    return state


# ---------------------------------------------------------------- persisted lock state

def state_path(data_dir: str | os.PathLike[str]) -> pathlib.Path:
    return pathlib.Path(data_dir) / STATE_FILE


def _read_json_lock_state(data_dir: str | os.PathLike[str]) -> dict[str, Any]:
    try:
        value = json.loads(state_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json_lock_state(data_dir: str | os.PathLike[str], state: Mapping[str, Any]) -> pathlib.Path:
    path = state_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".supervisor-handover-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dict(state), f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def migrate_legacy_lock_state(
    db_store: Any,
    data_dir: str | os.PathLike[str] | None,
) -> dict[str, Any]:
    """Atomically import legacy JSON lock state into SQLite only if SQLite state remains absent."""
    if db_store is not None and hasattr(db_store, "read_supervisor_handover"):
        state = db_store.read_supervisor_handover()
        if isinstance(state, dict) and state:
            return state
    if data_dir is not None:
        legacy = _read_json_lock_state(data_dir)
        if legacy:
            if db_store is not None and hasattr(db_store, "import_supervisor_handover_if_absent"):
                try:
                    _, current = db_store.import_supervisor_handover_if_absent(legacy)
                    if isinstance(current, dict) and current:
                        return current
                except OSError:
                    pass
            return legacy
    return {}


def read_db_lock_state(
    db_store: Any,
    data_dir: str | os.PathLike[str] | None = None,
    *,
    migrate: bool = False,
) -> dict[str, Any]:
    """Read lock state from SQLite board.db, falling back to legacy JSON without mutating by default."""
    if migrate:
        return migrate_legacy_lock_state(db_store, data_dir)
    if db_store is not None and hasattr(db_store, "read_supervisor_handover"):
        state = db_store.read_supervisor_handover()
        if isinstance(state, dict) and state:
            return state
    if data_dir is not None:
        legacy = _read_json_lock_state(data_dir)
        if legacy:
            return legacy
    return {}


def write_db_lock_state(db_store: Any, state: Mapping[str, Any]) -> dict[str, Any]:
    """Persist lock state directly into SQLite board.db."""
    saved = db_store.write_supervisor_handover(state)
    return dict(saved) if isinstance(saved, Mapping) else dict(state)


def try_acquire_lock(
    db_store: Any,
    decision: HandoverDecision,
    settings: Mapping[str, Any] | None = None,
    *,
    brief: str = "",
    now: Now = None,
    data_dir: str | os.PathLike[str] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically acquire the SQLite handover lock, importing any active legacy JSON lock only if SQLite is absent."""
    secs = _epoch(now)
    legacy: dict[str, Any] | None = None
    if data_dir is not None:
        raw_legacy = _read_json_lock_state(data_dir)
        if raw_legacy:
            legacy = raw_legacy
    candidate = record_handover(decision, settings, secs, brief=brief)
    acquired, lock = db_store.acquire_supervisor_handover_lock(
        candidate,
        now_epoch=secs,
        legacy_state=legacy,
    )
    return bool(acquired), dict(lock)


def read_lock_state(data_dir: str | os.PathLike[str], *, db_store: Any = None) -> dict[str, Any]:
    """The lock state from SQLite board.db (when present) or legacy JSON, or {} when missing/unreadable."""
    if db_store is not None:
        return read_db_lock_state(db_store, data_dir)
    db_path = pathlib.Path(data_dir) / "board.db"
    if db_path.is_file():
        from .db import SqliteBoardStore
        return read_db_lock_state(SqliteBoardStore(db_path), data_dir)
    return _read_json_lock_state(data_dir)


def write_lock_state(data_dir: str | os.PathLike[str], state: Mapping[str, Any], *, db_store: Any = None) -> pathlib.Path:
    """Persist lock state: writes SQLite when db_store is supplied, or atomic legacy JSON (mirroring to existing board.db)."""
    if db_store is not None:
        write_db_lock_state(db_store, state)
        db_path = getattr(db_store, "path", None)
        return pathlib.Path(db_path) if db_path is not None else state_path(data_dir)
    path = _write_json_lock_state(data_dir, state)
    db_path = pathlib.Path(data_dir) / "board.db"
    if db_path.is_file():
        from .db import SqliteBoardStore
        SqliteBoardStore(db_path).write_supervisor_handover(state)
    return path


# ---------------------------------------------------------------- brief

def _items(values: Iterable[Any] | None) -> list[str]:
    out = []
    for v in values or ():
        if isinstance(v, Mapping):
            ident = str(v.get("id") or v.get("number") or "").strip()
            title = str(v.get("title") or v.get("name") or "").strip()
            state = str(v.get("state") or v.get("status") or "").strip()
            text = " ".join(p for p in (ident, title) if p)
            if state:
                text += f" ({state})"
        else:
            text = str(v).strip()
        if text:
            out.append(text)
    return out


def _section(
    title: str,
    values: list[str],
    *,
    fence_untrusted: Callable[[str, list[str]], list[str]] | None = None,
) -> list[str]:
    lines = [f"## {title}", ""]
    if not values:
        lines.append("- none")
    elif fence_untrusted is not None:
        lines += fence_untrusted(title, [f"- {v}" for v in values])
    else:
        lines += [f"- {v}" for v in values]
    lines.append("")
    return lines


def render_handover_brief(
    decision: HandoverDecision,
    *,
    generation: int | None = None,
    open_threads: Iterable[Any] | None = None,
    open_prs: Iterable[Any] | None = None,
    directives: Iterable[str] | None = None,
    next_actions: Iterable[str] | None = None,
    now: Now = None,
    fence_rule: str = "",
    fence_untrusted: Callable[[str, list[str]], list[str]] | None = None,
) -> str:
    """A deterministic Markdown brief for the next supervisor ("Board N+1" when the current generation N is given)."""
    title = f"Board {generation + 1}" if generation is not None else "Next supervisor"
    remaining = "unknown" if decision.remaining_pct is None else f"{decision.remaining_pct:g}%"
    lines = [f"# Supervisor handover: {title}", ""]
    if now is not None:
        lines += [f"Prepared: {_iso(_epoch(now))}", ""]
    lines += [
        f"- Active supervisor engine: {decision.from_engine or 'unknown'}",
        f"- Target supervisor engine: {decision.to_engine or 'none'}",
        f"- Remaining quota of the active engine: {remaining}",
        f"- Reason: {decision.reason}",
        "",
    ]
    thread_items = _items(open_threads)
    pr_items = _items(open_prs)
    if fence_rule and (thread_items or pr_items):
        lines += [fence_rule, ""]
    lines += _section("Open threads", thread_items, fence_untrusted=fence_untrusted)
    lines += _section("Open pull requests", pr_items, fence_untrusted=fence_untrusted)
    lines += _section("Standing directives", _items(directives))
    lines += _section("Next actions", _items(next_actions))
    return "\n".join(lines).rstrip() + "\n"
