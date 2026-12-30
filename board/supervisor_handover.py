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
  read_lock_state / write_lock_state   the lock state: in board.db when a SQLite store is passed, else (and as the
                                   legacy read fallback) <data>/supervisor-handover-state.json (atomic write)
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
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

STATE_FILE = "supervisor-handover-state.json"
DEFAULT_THRESHOLD_PCT = 5.0
MAX_THRESHOLD_PCT = 50.0
DEFAULT_LOCK_HOURS = 6.0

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


# ---------------------------------------------------------------- settings

def _continuity(settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    c = (settings or {}).get("continuity")
    return c if isinstance(c, Mapping) else {}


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
    if isinstance(order, (list, tuple)):
        return _engines(order)
    if isinstance(order, Mapping):
        return _engines(order.get("orch")) or _engines(order.get("work"))
    return []


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _number(settings: Mapping[str, Any] | None, key: str, default: float) -> float:
    for source in (_continuity(settings), settings or {}):
        if key in source:
            raw = source[key]
            if isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if math.isfinite(value) else default
    return default


def handover_threshold_pct(settings: Mapping[str, Any] | None) -> float:
    value = _number(settings, "supervisor_handover_pct", DEFAULT_THRESHOLD_PCT)
    return min(MAX_THRESHOLD_PCT, max(0.0, value))


def handover_lock_hours(settings: Mapping[str, Any] | None) -> float:
    value = _number(settings, "supervisor_handover_lock_hours", DEFAULT_LOCK_HOURS)
    return max(0.0, value)


# ---------------------------------------------------------------- time and quota helpers

def _epoch(now: Now) -> float:
    if now is None:
        return _dt.datetime.now(_dt.UTC).timestamp()
    if isinstance(now, _dt.datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=_dt.UTC)
        return now.timestamp()
    return float(now)


def _iso(secs: float) -> str:
    return _dt.datetime.fromtimestamp(secs, _dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(stamp: Any) -> float | None:
    finite = _finite_float(stamp)
    if finite is not None:
        return finite
    if isinstance(stamp, (int, float, bool)):
        return None
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        d = _dt.datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.UTC)
    return d.timestamp()


def remaining_of(reading: Any) -> float | None:
    """A quota reading as one percentage: a finite number, or a dict whose "weekly" value counts (else "5h"/"five_hour")."""
    if isinstance(reading, bool):
        return None
    if isinstance(reading, (int, float)):
        return _finite_float(reading)
    if isinstance(reading, Mapping):
        for key in ("weekly", "week", "7d", "5h", "five_hour", "remaining_pct"):
            val = _finite_float(reading.get(key))
            if val is not None:
                return val
    return None


def _health(entry: Any) -> tuple[bool, float | None]:
    """(available, remaining %) of an available_engines entry: a bool, a finite number, or a dict."""
    if isinstance(entry, bool):
        return entry, None
    if isinstance(entry, (int, float)):
        val = _finite_float(entry)
        return (True, val) if val is not None else (False, None)
    if isinstance(entry, Mapping):
        up = entry.get("available", entry.get("healthy", True))
        if entry.get("exhausted") or entry.get("out"):
            up = False
        quota = entry.get("remaining_pct", entry.get("quota"))
        if isinstance(quota, bool) or (isinstance(quota, (int, float)) and _finite_float(quota) is None):
            return False, None      # a bool or NaN/inf reading is an invalid reading: never a healthy target
        return bool(up), remaining_of(quota if quota is not None else entry)
    return False, None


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
    if remaining is None or not math.isfinite(remaining):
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
                    now: Now = None) -> dict[str, Any]:
    """The lock state to persist once a handover fired."""
    secs = _epoch(now)
    return {
        "last_fired_at": _iso(secs),
        "from_engine": decision.from_engine,
        "to_engine": decision.to_engine,
        "remaining_pct": decision.remaining_pct,
        "next_allowed_at": _iso(secs + handover_lock_hours(settings) * 3600.0),
    }


# ---------------------------------------------------------------- persisted lock state

def state_path(data_dir: str | os.PathLike[str]) -> pathlib.Path:
    return pathlib.Path(data_dir) / STATE_FILE


def read_lock_state(data_dir: str | os.PathLike[str], store: Any = None) -> dict[str, Any]:
    """The lock state, or {} when none is stored. With a SQLite store (handover_state()) the board.db row counts; an
    empty row falls back to the legacy <data>/supervisor-handover-state.json. A file that is missing or unreadable is {}."""
    if store is not None:
        try:
            row = store.handover_state()
        except Exception:
            row = {}
        if row:
            return dict(row)
    try:
        value = json.loads(state_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_lock_state(data_dir: str | os.PathLike[str], state: Mapping[str, Any], store: Any = None) -> pathlib.Path:
    """Write the lock state: into board.db with a SQLite store (put_handover_state()), else atomically into the JSON file
    (a temporary file in the same folder, then a replace). Returns the legacy file's path."""
    path = state_path(data_dir)
    if store is not None:
        store.put_handover_state(state)
        return path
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


def _section(title: str, values: list[str]) -> list[str]:
    lines = [f"## {title}", ""]
    lines += [f"- {v}" for v in values] if values else ["- none"]
    lines.append("")
    return lines


def render_handover_brief(decision: HandoverDecision, *, generation: int | None = None,
                          open_threads: Iterable[Any] | None = None, open_prs: Iterable[Any] | None = None,
                          directives: Iterable[str] | None = None, next_actions: Iterable[str] | None = None,
                          now: Now = None) -> str:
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
    lines += _section("Open threads", _items(open_threads))
    lines += _section("Open pull requests", _items(open_prs))
    lines += _section("Standing directives", _items(directives))
    lines += _section("Next actions", _items(next_actions))
    return "\n".join(lines).rstrip() + "\n"
