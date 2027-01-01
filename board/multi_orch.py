"""Multi-Orchestrator (1..N ORCHs): permanent base orchestrator plus scoped batch orchestrators.

Owner's design:
- Always one permanent "base" orchestrator (backed by thread "ORCH") that owns all unscoped threads.
- When dispatching a batch of threads, spawn a dedicated scoped orchestrator (`role="batch"`) for those threads.
- Thread events/decisions route ONLY to the thread's owning scoped orchestrator (defaulting to "base"),
  keeping high-frequency batch coordination tucked away from the base orchestrator.
- Scoped orchestrators auto-retire once every thread in their scope finishes.
"""
from __future__ import annotations

import copy
import re
import time
import uuid
from typing import Any, Literal

from . import batches, config, conv_links, events, store, textrules
from . import tags as tagrules

BASE_ID = "base"
BASE_THREAD = "ORCH"
ROLES = ("base", "batch")
STATUSES = ("active", "draining", "retired")
MAX_ACTIVE_SCOPED = 64
MAX_ACTIVE_CEILING = 1000           # board-settings.json "max_active_orchestrators" may raise the cap up to this
CAPABILITY_PROFILES = ("minimal", "code", "review", "ops", "web", "comms")
_ENGINE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,79}$")
MAX_SCOPE_THREADS = 100
MAX_PENDING_EVENTS = 200
MAX_RETIRED_KEPT = 50
_ORCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,47}$")

OrchRole = Literal["base", "batch"]
OrchStatus = Literal["active", "draining", "retired"]


class ScopeConflictError(ValueError):
    """Raised when a thread is already owned by another active scoped orchestrator."""

    def __init__(self, conflicts: dict[str, str]) -> None:
        detail = ", ".join(f"{tid} (owned by {oid})" for tid, oid in sorted(conflicts.items()))
        super().__init__(f"threads already owned by an active scoped orchestrator: {detail}")
        self.conflicts = conflicts


class OrchestratorCapError(RuntimeError):
    """Raised when active scoped orchestrators exceed MAX_ACTIVE_SCOPED."""


def active_cap() -> int:
    """How many scoped orchestrators may be active at once: MAX_ACTIVE_SCOPED, or board-settings.json's
    "max_active_orchestrators" when that is higher (never below MAX_ACTIVE_SCOPED, never above MAX_ACTIVE_CEILING)."""
    raw = config.setting("max_active_orchestrators", None)
    try:
        wanted = int(raw) if raw is not None and not isinstance(raw, bool) else 0
    except (TypeError, ValueError):
        wanted = 0
    return max(MAX_ACTIVE_SCOPED, min(wanted, MAX_ACTIVE_CEILING))


def active_scoped_count() -> int:
    with store.lock:
        return sum(1 for oid, r in _registry().items()
                   if oid != BASE_ID and isinstance(r, dict) and r.get("status") in ("active", "draining"))


def normalize_capability_profile(raw: Any) -> str:
    """"" (none) or one of CAPABILITY_PROFILES; ValueError otherwise."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("capability_profile must be a string")
    clean = raw.strip().lower()
    if clean and clean not in CAPABILITY_PROFILES:
        raise ValueError("capability_profile must be one of: " + ", ".join(CAPABILITY_PROFILES))
    return clean


def _clean_engine(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("engine must be a string")
    clean = raw.strip().lower()
    if clean and not _ENGINE_RE.match(clean):
        raise ValueError("engine must be a short lowercase name such as claude or codex")
    return clean


def _clean_model(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("model must be a string")
    clean = raw.strip()
    if clean and not _MODEL_RE.match(clean):
        raise ValueError("model must be a short model name")
    return clean


def _registry() -> dict[str, dict[str, Any]]:
    box = store.state.setdefault("orchestrators", {})
    if not isinstance(box, dict):
        box = {}
        store.state["orchestrators"] = box
    return box


def _make_base() -> dict[str, Any]:
    return {
        "orch_id": BASE_ID,
        "role": "base",
        "thread_id": BASE_THREAD,
        "scope_thread_ids": [],
        "scope_repos": [],
        "batch_id": "",
        "status": "active",
        "created_at": store.now(),
        "retired_at": None,
        "summary": "Base board orchestrator",
        "pending_events": [],
        "decisions_routed": 0,
    }


def ensure_base() -> dict[str, Any]:
    """Ensure the permanent base orchestrator exists and is active. Safe to call repeatedly."""
    with store.lock:
        reg = _registry()
        base = reg.get(BASE_ID)
        if not isinstance(base, dict):
            base = _make_base()
            reg[BASE_ID] = base
        else:
            base["orch_id"] = BASE_ID
            base["role"] = "base"
            base["thread_id"] = BASE_THREAD
            base["status"] = "active"
            base["retired_at"] = None
            if not isinstance(base.get("scope_thread_ids"), list):
                base["scope_thread_ids"] = []
            if not isinstance(base.get("scope_repos"), list):
                base["scope_repos"] = []
            if not isinstance(base.get("pending_events"), list):
                base["pending_events"] = []
        return _view_locked(base)


def _thread_finished_locked(tid: str) -> bool:
    t = store.state["threads"].get(tid)
    if t is None:
        return True
    return batches.finished(t)


def _view_locked(rec: dict[str, Any]) -> dict[str, Any]:
    """Project one orchestrator record with live scope progress counters. Called under store.lock."""
    out = copy.deepcopy(rec)
    role = str(out.get("role") or "batch")
    if role == "base":
        scoped_active: set[str] = set()
        for oid, other in _registry().items():
            if oid != BASE_ID and isinstance(other, dict) and other.get("status") in ("active", "draining"):
                scoped_active.update(str(t) for t in (other.get("scope_thread_ids") or []))
        owned = [
            tid for tid in store.state["threads"]
            if tid != BASE_THREAD and tid not in scoped_active
        ]
        pending_count = len((store.state.get("orchEvents") or {}).get("pending") or [])
    else:
        owned = [str(tid) for tid in (out.get("scope_thread_ids") or [])]
        pending_count = len(out.get("pending_events") or [])
    finished_count = sum(1 for tid in owned if _thread_finished_locked(tid))
    out["progress"] = {
        "total": len(owned),
        "finished": finished_count,
        "active": max(0, len(owned) - finished_count),
    }
    out["pending_event_count"] = pending_count
    out["cloud"] = bool(out.get("cloud"))
    out["where"] = "cloud" if out["cloud"] else "local"
    for key in ("engine", "model", "capability_profile"):
        out[key] = str(out.get(key) or "")
    out["tags"] = [str(x) for x in (out.get("tags") or []) if isinstance(x, str)]
    return out


def list_orchestrators(*, include_retired: bool = True) -> list[dict[str, Any]]:
    """Return base orchestrator followed by scoped orchestrators (newest first)."""
    ensure_base()
    with store.lock:
        reg = _registry()
        items: list[dict[str, Any]] = []
        base = reg.get(BASE_ID)
        if isinstance(base, dict):
            items.append(_view_locked(base))
        scoped = [
            _view_locked(rec) for oid, rec in reg.items()
            if oid != BASE_ID and isinstance(rec, dict)
            and (include_retired or rec.get("status") != "retired")
        ]
        scoped.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        items.extend(scoped)
        return items


def get_orchestrator(orch_id: str) -> dict[str, Any] | None:
    if orch_id == BASE_ID:
        return ensure_base()
    with store.lock:
        rec = _registry().get(orch_id)
        return _view_locked(rec) if isinstance(rec, dict) else None


def owner_of(tid: str) -> str:
    """Resolve the orchestrator id that owns thread `tid` (active/draining scoped orch, else 'base')."""
    if not tid or tid == BASE_THREAD:
        return BASE_ID
    with store.lock:
        return _owner_of_locked(tid)


def _owner_of_locked(tid: str) -> str:
    reg = _registry()
    t = store.state["threads"].get(tid)
    if isinstance(t, dict):
        hint = str(t.get("orchId") or "")
        if hint and hint != BASE_ID:
            rec = reg.get(hint)
            if isinstance(rec, dict) and rec.get("status") in ("active", "draining") and tid in (rec.get("scope_thread_ids") or []):
                return hint
    for oid, rec in reg.items():
        if oid == BASE_ID or not isinstance(rec, dict):
            continue
        if rec.get("status") in ("active", "draining") and tid in (rec.get("scope_thread_ids") or []):
            return oid
    return BASE_ID


def spawn_scoped(
    scope_thread_ids: list[str],
    *,
    summary: str = "",
    batch_id: str = "",
    scope_repos: list[str] | None = None,
    orch_id: str = "",
    actor: str = "user",
    require_existing: bool = True,
    cloud: bool = False,
    engine: str = "",
    model: str = "",
    tags: list[str] | None = None,
    capability_profile: str = "",
    allow_empty_scope: bool = False,
) -> dict[str, Any]:
    """Spawn a dedicated scoped orchestrator (`role='batch'`) for a batch of threads. With allow_empty_scope the scope
    may be empty: a ready pool orchestrator Super keeps at hand (it never auto-retires, having no threads to finish).
    cloud/engine/model/tags/capability_profile describe where and how it runs; they are recorded on the record."""
    ensure_base()
    if scope_thread_ids is None and allow_empty_scope:
        scope_thread_ids = []
    if not isinstance(scope_thread_ids, list) or (not scope_thread_ids and not allow_empty_scope):
        raise ValueError("scope_thread_ids must be a non-empty list of thread ids")
    if not isinstance(cloud, bool):
        raise ValueError("cloud must be true or false")
    clean_engine = _clean_engine(engine)
    clean_model = _clean_model(model)
    clean_tags = tagrules.normalize_tags(tags)
    profile = normalize_capability_profile(capability_profile)
    cleaned_ids: list[str] = []
    seen: set[str] = set()
    for raw in scope_thread_ids:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("each thread id in scope_thread_ids must be a non-empty string")
        tid = raw.strip()
        if tid == BASE_THREAD:
            raise ValueError("ORCH cannot be placed inside a scoped orchestrator")
        if tid not in seen:
            seen.add(tid)
            cleaned_ids.append(tid)
    if len(cleaned_ids) > MAX_SCOPE_THREADS:
        raise ValueError(f"a scoped orchestrator can own at most {MAX_SCOPE_THREADS} threads")

    repos: list[str] = []
    if scope_repos is not None:
        if not isinstance(scope_repos, list) or not all(isinstance(r, str) for r in scope_repos):
            raise ValueError("scope_repos must be a list of repository identifiers")
        repos = list(dict.fromkeys(r.strip() for r in scope_repos if r.strip()))

    custom_id = orch_id.strip()
    if custom_id:
        if custom_id == BASE_ID or not _ORCH_ID_RE.match(custom_id):
            raise ValueError("invalid orch_id (use 2-48 alphanumeric, '-' or '_' characters; 'base' is reserved)")

    with store.lock:
        reg = _registry()
        active_scoped = sum(
            1 for oid, r in reg.items()
            if oid != BASE_ID and isinstance(r, dict) and r.get("status") in ("active", "draining")
        )
        cap = active_cap()
        if active_scoped >= cap:
            raise OrchestratorCapError(f"at most {cap} active scoped orchestrators allowed")

        if require_existing:
            missing = [tid for tid in cleaned_ids if tid not in store.state["threads"]]
            if missing:
                raise ValueError("unknown threads: " + ", ".join(missing))

        conflicts: dict[str, str] = {}
        for tid in cleaned_ids:
            owner = _owner_of_locked(tid)
            if owner != BASE_ID:
                conflicts[tid] = owner
        if conflicts:
            raise ScopeConflictError(conflicts)

        oid = custom_id or f"orch_{uuid.uuid4().hex[:8]}"
        if oid in reg:
            raise ValueError(f"orchestrator {oid} already exists")

        clean_summary = textrules.short(" ".join(str(summary or "").split()), 240)
        if not clean_summary:
            clean_summary = (f"Scoped batch orchestrator for {len(cleaned_ids)} thread(s)" if cleaned_ids
                             else f"Ready pool orchestrator ({'cloud' if cloud else 'local'})")

        rec: dict[str, Any] = {
            "orch_id": oid,
            "role": "batch",
            "thread_id": oid,
            "scope_thread_ids": cleaned_ids,
            "scope_repos": repos,
            "batch_id": str(batch_id or "").strip(),
            "status": "active",
            "created_at": store.now(),
            "retired_at": None,
            "summary": clean_summary,
            "pending_events": [],
            "decisions_routed": 0,
            "created_by": actor,
            "cloud": cloud,
            "where": "cloud" if cloud else "local",
            "engine": clean_engine,
            "model": clean_model,
            "tags": clean_tags,
            "capability_profile": profile,
        }
        reg[oid] = rec
        for tid in cleaned_ids:
            t = store.state["threads"].get(tid)
            if isinstance(t, dict):
                t["orchId"] = oid
        view = _view_locked(rec)

    store.log_decision({
        "thread": BASE_THREAD,
        "decision": "orchestrator-spawned",
        "source": actor,
        "orch_id": view["orch_id"],
        "scope_thread_ids": cleaned_ids,
        "batch_id": view["batch_id"],
        "where": view["where"],
        "message": view["summary"],
    })
    conv_links.record_orch_turn(view["orch_id"], view["summary"], principal=actor, meta={"kind": "spawn"})   # saves
    return view


def route_event_if_scoped(
    tid: str,
    kind: str,
    line: str,
    level: str,
    *,
    now_s: float | None = None,
    detail: str = "",
    batch: str = "",
) -> str | None:
    """If `tid` belongs to an active/draining scoped orchestrator, store the event in that orchestrator's
    private inbox and return its `orch_id` so the event never leaks into Base ORCH. Otherwise return None."""
    if not events.is_valid_kind(kind):
        return None
    tid, line = events.resolve_target(tid, line)
    if tid == BASE_THREAD:
        return None
    now_s = now_s or time.time()
    routed_oid: str | None = None
    with store.lock:
        oid = _owner_of_locked(tid)
        if oid == BASE_ID:
            return None
        rec = _registry().get(oid)
        if not isinstance(rec, dict):
            return None
        t = store.state["threads"].get(tid) or {}
        pending = rec.setdefault("pending_events", [])
        ev: dict[str, Any] = {
            "thread": tid,
            "title": str(t.get("title") or ""),
            "decision": kind,
            "line": textrules.short(line, 160),
            "at": now_s,
            "level": level,
        }
        if detail:
            ev["detail"] = detail[:events.DETAIL_MAX]
        if batch:
            ev["batch"] = batch
        same = next(
            (e for e in pending if e.get("thread") == tid and e.get("decision") == kind and e.get("line") == ev["line"]),
            None,
        )
        if same is not None:
            same["level"] = min((same.get("level"), level), key=events.level_delay)
        else:
            pending.append(ev)
            if len(pending) > MAX_PENDING_EVENTS:
                del pending[:-MAX_PENDING_EVENTS]
        rec["decisions_routed"] = int(rec.get("decisions_routed") or 0) + 1
        routed_oid = oid
    # No scoped orchestrator runs its own consumer loop yet, so Base ORCH's loop hears the event too.
    mirrored = events.record_event(tid, kind, line, level=level, now_s=now_s, detail=detail, batch=batch, respect_scope=False)
    if mirrored:
        with store.lock:
            for e in rec.get("pending_events") or []:
                if e.get("thread") == tid and e.get("decision") == kind and e.get("line") == ev["line"]:
                    e["mirrored"] = True
    store.save_and_push()
    return routed_oid


def route_decision(
    tid: str,
    kind: str,
    line: str,
    *,
    level: str | None = None,
    detail: str = "",
    batch: str = "",
    now_s: float | None = None,
) -> dict[str, Any]:
    """Route a thread decision/event strictly to its owning orchestrator (scoped batch orch or 'base')."""
    ensure_base()
    lvl = level or events.event_level(kind, "")
    now_val = now_s or time.time()
    scoped_oid = route_event_if_scoped(tid, kind, line, lvl, now_s=now_val, detail=detail, batch=batch)
    if scoped_oid is not None:
        return {"orch_id": scoped_oid, "role": "batch", "routed": True, "thread_id": tid, "kind": kind, "level": lvl}
    recorded = events.record_event(tid, kind, line, level=lvl, now_s=now_val, detail=detail, batch=batch, respect_scope=False)
    if recorded:
        with store.lock:
            base = _registry().get(BASE_ID)
            if isinstance(base, dict):
                base["decisions_routed"] = int(base.get("decisions_routed") or 0) + 1
    return {"orch_id": BASE_ID, "role": "base", "routed": recorded, "thread_id": tid, "kind": kind, "level": lvl}


def drain(orch_id: str, *, reason: str = "", actor: str = "user") -> dict[str, Any]:
    """Mark a scoped orchestrator as draining."""
    if orch_id == BASE_ID:
        raise ValueError("cannot drain the base orchestrator")
    with store.lock:
        rec = _registry().get(orch_id)
        if not isinstance(rec, dict):
            raise KeyError(f"no such orchestrator: {orch_id}")
        if rec.get("status") == "retired":
            return _view_locked(rec)
        rec["status"] = "draining"
        if reason:
            rec["drain_reason"] = textrules.short(reason, 200)
        view = _view_locked(rec)
    store.log_decision({
        "thread": BASE_THREAD,
        "decision": "orchestrator-draining",
        "source": actor,
        "orch_id": orch_id,
        "reason": textrules.short(reason, 200),
    })
    store.save_and_push()
    return view


def _hand_back_pending_locked(rec: dict[str, Any]) -> int:
    """Move every unread scoped event to Base ORCH's box so a retired orchestrator abandons no signal."""
    pending = rec.get("pending_events") or []
    rec["pending_events"] = []
    box = events.events_box()
    n = 0
    for e in pending:
        if not isinstance(e, dict) or e.get("mirrored"):
            continue          # Base ORCH already holds a copy
        if any(b["thread"] == e.get("thread") and b["decision"] == e.get("decision") and b["line"] == e.get("line")
               for b in box["pending"]):
            continue
        box["pending"].append({k: v for k, v in e.items() if k != "mirrored"})
        n += 1
    return n


def _prune_retired_locked() -> int:
    """Keep the registry small: only the MAX_RETIRED_KEPT most recently retired orchestrators stay listed."""
    reg = _registry()
    retired = sorted(((str(r.get("retired_at") or ""), oid) for oid, r in reg.items()
                      if oid != BASE_ID and isinstance(r, dict) and r.get("status") == "retired"))
    drop = retired[:-MAX_RETIRED_KEPT] if len(retired) > MAX_RETIRED_KEPT else []
    for _stamp, oid in drop:
        reg.pop(oid, None)
    return len(drop)


def retire(orch_id: str, *, reason: str = "", actor: str = "user", now: str | None = None) -> dict[str, Any]:
    """Retire a scoped orchestrator. Base orchestrator can never be retired."""
    if orch_id == BASE_ID:
        raise ValueError("cannot retire the base orchestrator")
    stamp = now or store.now()
    with store.lock:
        rec = _registry().get(orch_id)
        if not isinstance(rec, dict):
            raise KeyError(f"no such orchestrator: {orch_id}")
        was_retired = rec.get("status") == "retired"
        rec["status"] = "retired"
        rec["retired_at"] = rec.get("retired_at") or stamp
        if reason:
            rec["retire_reason"] = textrules.short(reason, 200)
        for tid in rec.get("scope_thread_ids") or []:
            t = store.state["threads"].get(tid)
            if isinstance(t, dict) and t.get("orchId") == orch_id:
                t.pop("orchId", None)
        handed = _hand_back_pending_locked(rec)
        view = _view_locked(rec)
        _prune_retired_locked()
    if handed:
        store.log_decision({
            "thread": BASE_THREAD, "decision": "orchestrator-events-handed-back", "source": actor,
            "orch_id": orch_id, "count": handed,
        })
    if not was_retired:
        store.log_decision({
            "thread": BASE_THREAD,
            "decision": "orchestrator-retired",
            "source": actor,
            "orch_id": orch_id,
            "scope_thread_ids": view["scope_thread_ids"],
            "reason": textrules.short(reason or "retired", 200),
        })
        store.save_and_push()
    return view


def candidates_to_retire() -> list[dict[str, Any]]:
    """Scoped orchestrators whose scoped threads have all finished (ready for auto-retirement)."""
    ensure_base()
    ready: list[dict[str, Any]] = []
    with store.lock:
        for oid, rec in _registry().items():
            if oid == BASE_ID or not isinstance(rec, dict):
                continue
            if rec.get("status") not in ("active", "draining"):
                continue
            scope = [str(tid) for tid in (rec.get("scope_thread_ids") or [])]
            if scope and all(_thread_finished_locked(tid) for tid in scope):
                ready.append(_view_locked(rec))
    return ready


def auto_retire_completed(*, now: str | None = None, actor: str = "board") -> list[str]:
    """Auto-retire every scoped orchestrator whose scoped threads have all finished."""
    ready = candidates_to_retire()
    retired: list[str] = []
    stamp = now or store.now()
    for item in ready:
        oid = str(item["orch_id"])
        total = int((item.get("progress") or {}).get("total") or len(item.get("scope_thread_ids") or []))
        retire(oid, reason=f"all {total} scoped thread(s) finished", actor=actor, now=stamp)
        retired.append(oid)
    return retired


def orch_snapshot(orch_id: str) -> dict[str, Any]:
    """Return only the threads owned by `orch_id` and its pending inbox events."""
    ensure_base()
    with store.lock:
        reg = _registry()
        rec = reg.get(orch_id)
        if not isinstance(rec, dict):
            raise KeyError(f"no such orchestrator: {orch_id}")
        if orch_id == BASE_ID:
            scoped_active: set[str] = set()
            for oid, other in reg.items():
                if oid != BASE_ID and isinstance(other, dict) and other.get("status") in ("active", "draining"):
                    scoped_active.update(str(t) for t in (other.get("scope_thread_ids") or []))
            tids = [tid for tid in store.state["threads"] if tid != BASE_THREAD and tid not in scoped_active]
            pending = copy.deepcopy((store.state.get("orchEvents") or {}).get("pending") or [])
        else:
            tids = [str(tid) for tid in (rec.get("scope_thread_ids") or [])]
            pending = copy.deepcopy(rec.get("pending_events") or [])
        return {
            "orchestrator": _view_locked(rec),
            "thread_ids": tids,
            "pending_events": pending,
        }


def watch() -> list[str]:
    """Periodic watch callback for Board's events_loop."""
    return auto_retire_completed(actor="board")
