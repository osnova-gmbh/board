"""Supervisor handover on the live board: the glue between board/supervisor_handover.py (pure decision, lock and brief) and
the running board (quota readings, board.db, the settings file, the HTTP routes and the opt-in periodic watch).

  preview(overrides)   GET /api/supervisor/handover: settings, the persisted lock and a dry-run decision
  check(overrides)     POST /api/supervisor/handover/check: the decision only, nothing written
  trigger(overrides)   POST /api/supervisor/handover/trigger: the decision; once it fires (and no lock holds) the lock
                       is written to board.db and the brief is rendered
  tick()               orch.WATCHES: the same trigger, only with "supervisor_handover": {"enabled": true} (default off)

The lock lives in board.db (supervisor_handover table); a legacy <data>/supervisor-handover-state.json is still read.
Overrides (request body): "engine" (the active supervisor engine), "quotas" ({engine: remaining % or reading}), "settings"
(merged over the board's own, "continuity" key by key)."""
from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

from . import agents, config, continuity, db, quota, store
from . import supervisor_handover as sh

_lock = threading.Lock()          # one trigger at a time: two paired heartbeats never both write the lock
_MAX_THREADS = 20


def own_settings() -> dict[str, Any]:
    raw = config.setting("supervisor_handover", {})
    return raw if isinstance(raw, dict) else {}


def enabled() -> bool:
    return own_settings().get("enabled") is True


def _merged(overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {"continuity": dict(continuity.settings())}
    # the handover knobs may sit beside "continuity" too (sh._number reads both)
    extra = (overrides or {}).get("settings")
    if isinstance(extra, Mapping):
        for k, v in extra.items():
            if k == "continuity" and isinstance(v, Mapping):
                out["continuity"].update(v)
            else:
                out[k] = v
    return out


def _repo() -> Any:
    repo = store.board_store()
    return repo if isinstance(repo, db.SqliteBoardStore) else None


def read_lock() -> dict[str, Any]:
    return sh.read_lock_state(config.DATA, _repo())


def _live_remaining(engine: str, settings: Mapping[str, Any]) -> float | None:
    try:
        used = quota.used_pct(engine, settings=settings.get("continuity") or {})
    except Exception:
        return None
    return None if used is None else max(0.0, 100.0 - used)


def _inputs(overrides: Mapping[str, Any] | None, settings: Mapping[str, Any]) -> tuple[str, Any, dict[str, Any]]:
    given = overrides or {}
    engine = str(given.get("engine") or "").strip().lower()
    if not engine:
        try:
            engine = str(agents.own_engine("orch") or "").strip().lower()
        except Exception:
            engine = ""
    quotas = given.get("quotas")
    quotas = dict(quotas) if isinstance(quotas, Mapping) else {}
    quotas = {str(k).strip().lower(): v for k, v in quotas.items()}
    health: dict[str, Any] = {}
    for name in sh.supervisor_order(settings):
        if name in quotas:
            health[name] = quotas[name]
            continue
        with store.lock:
            out = continuity.is_out(name)
        health[name] = {"available": not out, "remaining_pct": _live_remaining(name, settings)}
    active = quotas[engine] if engine in quotas else _live_remaining(engine, settings)
    return engine, active, health


def evaluate(overrides: Mapping[str, Any] | None = None, now: sh.Now = None) -> tuple[sh.HandoverDecision, dict[str, Any]]:
    settings = _merged(overrides)
    engine, active, health = _inputs(overrides, settings)
    lock = read_lock()
    return sh.evaluate_handover(engine, active, settings, health, lock, now), settings


def _settings_view(settings: Mapping[str, Any]) -> dict[str, Any]:
    return {"enabled": enabled(), "threshold_pct": sh.handover_threshold_pct(settings),
            "lock_hours": sh.handover_lock_hours(settings), "order": sh.supervisor_order(settings)}


def preview(overrides: Mapping[str, Any] | None = None, now: sh.Now = None) -> dict[str, Any]:
    try:
        decision, settings = evaluate(overrides, now)
        view = _settings_view(settings)
        return {"ok": True, "settings": view, "lock": read_lock(), "decision": decision.to_dict()}
    except Exception as e:      # missing quota or a board without readings never makes a 500
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "settings": _settings_view(_merged(None)),
                "lock": read_lock(), "decision": None}


def check(overrides: Mapping[str, Any] | None = None, now: sh.Now = None) -> dict[str, Any]:
    decision, settings = evaluate(overrides, now)
    return {"ok": True, "triggered": decision.trigger, "locked": decision.next_allowed_at is not None,
            "decision": decision.to_dict(), "lock": read_lock(), "settings": _settings_view(settings)}


def _open_threads() -> list[str]:
    with store.lock:
        threads = dict(store.state.get("threads") or {})
    rows = [{"id": tid, "title": str(t.get("title") or ""), "state": str(t.get("status") or "")}
            for tid, t in threads.items() if isinstance(t, dict) and t.get("status") in ("working", "need")]
    return sh._items(rows[:_MAX_THREADS])


def trigger(overrides: Mapping[str, Any] | None = None, now: sh.Now = None) -> tuple[int, dict[str, Any]]:
    """(HTTP status, body): 200 when it fired or nothing was due, 409 while a handover's lock still holds."""
    with _lock:
        decision, settings = evaluate(overrides, now)
        lock = read_lock()
        if not decision.trigger:
            locked = decision.next_allowed_at is not None
            return (409 if locked else 200), {"ok": not locked, "triggered": False, "locked": locked,
                                              "decision": decision.to_dict(), "lock": lock, "brief": ""}
        brief = sh.render_handover_brief(decision, open_threads=_open_threads(), now=now)
        state = sh.record_handover(decision, settings, now)
        state.update(last_triggered_at=state["last_fired_at"], reason=decision.reason, brief=brief)
        repo = _repo()
        sh.write_lock_state(config.DATA, state, repo)
        try:
            store.log_decision({"thread": "BOARD", "decision": "supervisor-handover", "source": "board",
                                "from": decision.from_engine, "to": decision.to_engine, "reason": decision.reason})
        except Exception as e:      # the lock is written; a failed log line never undoes it
            print("supervisor handover log:", type(e).__name__, e, flush=True)
        return 200, {"ok": True, "triggered": True, "locked": False, "decision": decision.to_dict(),
                     "lock": read_lock(), "brief": brief}


def tick(now: float | None = None) -> None:
    """orch.WATCHES: opt-in (supervisor_handover.enabled), never raises into the watch loop."""
    if not enabled():
        return
    try:
        trigger(None, now if now is not None else time.time())
    except Exception as e:
        print("supervisor handover:", type(e).__name__, e, flush=True)
