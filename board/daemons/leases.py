"""Short BEGIN IMMEDIATE transactions serialize ownership checks and writes."""
from dataclasses import dataclass
from enum import StrEnum, auto
import time
from typing import Generic, TypeVar

from board.db import SqliteBoardStore


def clock_ms(now_ms: int | None) -> int:
    return time.time_ns() // 1_000_000 if now_ms is None else now_ms


@dataclass(frozen=True)
class ComponentLease:
    component_id: str
    role: str
    pid: int
    proc_start_ns: int
    epoch: int
    code_sha: str
    status: str
    telemetry_error: str
    heartbeat_at: int
    lease_until: int
    updated_at: int


@dataclass(frozen=True)
class RunLease:
    run_id: str
    thread_id: str
    mode: str
    agent_pid: int | None
    agent_start_ns: int | None
    control_endpoint: str
    remote_session_id: str
    log_path: str
    last_event_seq: int
    log_offset: int
    watchdog_id: str
    watchdog_epoch: int
    watchdog_lease_ms: int
    state: str
    created_at: int
    updated_at: int


class LeaseConflictKind(StrEnum):
    LEASE_NOT_HELD = auto()
    STALE_LEASE_OWNER = auto()
    FENCING_TOKEN_MISMATCH = auto()
    LEASE_EXPIRED = auto()


T = TypeVar("T")


@dataclass(frozen=True)
class LeaseResult(Generic[T]):
    ok: bool
    lease: T | None = None
    conflict: LeaseConflictKind | None = None
    detail: str = ""


def _check(lease: T | None, owner: bool, token: bool, expired: bool) -> LeaseResult[T]:
    if lease is None:
        kind = LeaseConflictKind.LEASE_NOT_HELD
    elif not owner:
        kind = LeaseConflictKind.STALE_LEASE_OWNER
    elif not token:
        kind = LeaseConflictKind.FENCING_TOKEN_MISMATCH
    elif expired:
        kind = LeaseConflictKind.LEASE_EXPIRED
    else:
        return LeaseResult(True, lease)
    return LeaseResult(False, lease, kind, kind.value.replace("_", " "))


def _component(con: SqliteBoardStore.LeaseConnection, key: str) -> ComponentLease | None:
    row = con.execute("SELECT * FROM component_leases WHERE component_id=?", (key,)).fetchone()
    return ComponentLease(**row) if row else None


def get_component_lease(store: SqliteBoardStore, component_id: str) -> ComponentLease | None:
    with store.lease_connection() as con:
        return _component(con, component_id)


def list_component_leases(store: SqliteBoardStore, *, role: str | None = None) -> list[ComponentLease]:
    with store.lease_connection() as con:
        return [ComponentLease(**r) for r in con.execute(
            "SELECT * FROM component_leases WHERE ? IS NULL OR role=? ORDER BY component_id", (role, role))]


def acquire_component_lease(store: SqliteBoardStore, component_id: str, role: str, pid: int, proc_start_ns: int,
                            ttl_ms: int, *, code_sha: str = "", status: str = "healthy",
                            now_ms: int | None = None) -> LeaseResult[ComponentLease]:
    with store.lease_connection(write=True) as con:
        now = clock_ms(now_ms)
        old = _component(con, component_id)
        if old and old.lease_until > now and (old.pid, old.proc_start_ns) != (pid, proc_start_ns):
            return _check(old, False, True, False)
        # Keep a high-water mark across strict CAS deletes, including same-PID reacquisition.
        previous = con.execute("SELECT epoch FROM component_epoch_history WHERE component_id=?", (component_id,)).fetchone()
        epoch = (old.epoch if old else previous[0] if previous else 0) + 1
        con.execute("""INSERT OR REPLACE INTO component_leases
            (component_id, role, pid, proc_start_ns, epoch, code_sha, status, heartbeat_at, lease_until, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)""", (component_id, role, pid, proc_start_ns, epoch, code_sha, status, now, now + ttl_ms, now))
        return LeaseResult(True, _component(con, component_id))


def renew_component_lease(store: SqliteBoardStore, component_id: str, pid: int, proc_start_ns: int,
                          expected_epoch: int, ttl_ms: int, *, status: str | None = None,
                          telemetry_error: str | None = None, now_ms: int | None = None) -> LeaseResult[ComponentLease]:
    with store.lease_connection(write=True) as con:
        now = clock_ms(now_ms)
        old = _component(con, component_id)
        result = _check(old, bool(old and (old.pid, old.proc_start_ns) == (pid, proc_start_ns)),
                        bool(old and old.epoch == expected_epoch), bool(old and old.lease_until <= now))
        if not result.ok:
            return result
        con.execute("""UPDATE component_leases SET epoch=epoch+1, heartbeat_at=?, lease_until=?, updated_at=?,
                    status=coalesce(?,status), telemetry_error=coalesce(?,telemetry_error) WHERE component_id=?""",
                    (now, now + ttl_ms, now, status, telemetry_error, component_id))
        return LeaseResult(True, _component(con, component_id))


def release_component_lease(store: SqliteBoardStore, component_id: str, pid: int, proc_start_ns: int,
                            expected_epoch: int) -> LeaseResult[ComponentLease]:
    with store.lease_connection(write=True) as con:
        old = _component(con, component_id)
        result = _check(old, bool(old and (old.pid, old.proc_start_ns) == (pid, proc_start_ns)),
                        bool(old and old.epoch == expected_epoch), False)
        if result.ok:
            con.execute("INSERT OR REPLACE INTO component_epoch_history VALUES (?,?)", (component_id, expected_epoch))
            con.execute("DELETE FROM component_leases WHERE component_id=?", (component_id,))
        return result


def mark_telemetry_degraded(store: SqliteBoardStore, component_id: str, error_text: str, *,
                            now_ms: int | None = None, expected_epoch: int | None = None) -> bool:
    with store.lease_connection(write=True) as con:
        return bool(con.execute("""UPDATE component_leases SET status='telemetry_degraded', telemetry_error=?, updated_at=?
            WHERE component_id=? AND (? IS NULL OR epoch=?) AND (status!='telemetry_degraded' OR telemetry_error!=?)""",
            (error_text, clock_ms(now_ms), component_id, expected_epoch, expected_epoch, error_text)).rowcount)


def _run(con: SqliteBoardStore.LeaseConnection, key: str) -> RunLease | None:
    row = con.execute("SELECT * FROM run_leases WHERE run_id=?", (key,)).fetchone()
    return RunLease(**row) if row else None


def get_run_lease(store: SqliteBoardStore, run_id: str) -> RunLease | None:
    with store.lease_connection() as con:
        return _run(con, run_id)


def list_run_leases(store: SqliteBoardStore) -> list[RunLease]:
    """Every run row, newest first: terminal rows let a restarted board-server learn how a run ended."""
    with store.lease_connection() as con:
        return [RunLease(**r) for r in con.execute("SELECT * FROM run_leases ORDER BY updated_at DESC, run_id")]


def upsert_run_lease(store: SqliteBoardStore, run_id: str, thread_id: str, mode: str, log_path: str, *,
                     agent_pid: int | None = None, agent_start_ns: int | None = None, control_endpoint: str = "",
                     remote_session_id: str = "", state: str = "running", now_ms: int | None = None) -> RunLease:
    with store.lease_connection(write=True) as con:
        now = clock_ms(now_ms)
        row = con.execute("""INSERT INTO run_leases
            (run_id,thread_id,mode,log_path,agent_pid,agent_start_ns,control_endpoint,remote_session_id,state,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET
            agent_pid=excluded.agent_pid, agent_start_ns=excluded.agent_start_ns, control_endpoint=excluded.control_endpoint,
            remote_session_id=excluded.remote_session_id, log_path=excluded.log_path, updated_at=excluded.updated_at
            RETURNING *""", (run_id, thread_id, mode, log_path, agent_pid, agent_start_ns, control_endpoint,
                             remote_session_id, state, now, now)).fetchone()
        return RunLease(**row)


def claim_run_lease(store: SqliteBoardStore, run_id: str, watchdog_id: str, ttl_ms: int, *,
                    now_ms: int | None = None) -> LeaseResult[RunLease]:
    if not watchdog_id:
        raise ValueError("missing watchdog id")
    with store.lease_connection(write=True) as con:
        now = clock_ms(now_ms)
        old = _run(con, run_id)
        if not old or old.state != "running":
            return _check(None, False, False, False)
        if old.watchdog_id and old.watchdog_lease_ms > now:
            return _check(old, False, True, False)
        con.execute("""UPDATE run_leases SET watchdog_id=?, watchdog_epoch=watchdog_epoch+1,
            watchdog_lease_ms=?, updated_at=? WHERE run_id=?""", (watchdog_id, now + ttl_ms, now, run_id))
        return LeaseResult(True, _run(con, run_id))


def _owned_run(con: SqliteBoardStore.LeaseConnection, run_id: str, watchdog_id: str, epoch: int, now: int) -> LeaseResult[RunLease]:
    old = _run(con, run_id)
    if not old or old.state != "running" or not old.watchdog_id:
        return _check(None, False, False, False)
    return _check(old, old.watchdog_id == watchdog_id, old.watchdog_epoch == epoch, old.watchdog_lease_ms <= now)


def renew_run_lease(store: SqliteBoardStore, run_id: str, watchdog_id: str, expected_epoch: int, ttl_ms: int, *,
                    log_offset: int | None = None, last_event_seq: int | None = None, now_ms: int | None = None) -> LeaseResult[RunLease]:
    with store.lease_connection(write=True) as con:
        now = clock_ms(now_ms)
        result = _owned_run(con, run_id, watchdog_id, expected_epoch, now)
        if not result.ok:
            return result
        con.execute("""UPDATE run_leases SET watchdog_epoch=watchdog_epoch+1, watchdog_lease_ms=?, updated_at=?,
            log_offset=max(log_offset,coalesce(?,log_offset)), last_event_seq=max(last_event_seq,coalesce(?,last_event_seq))
            WHERE run_id=?""", (now + ttl_ms, now, log_offset, last_event_seq, run_id))
        return LeaseResult(True, _run(con, run_id))


def _drop_run(store: SqliteBoardStore, run_id: str, watchdog_id: str, epoch: int, state: str,
              now_ms: int | None) -> LeaseResult[RunLease]:
    with store.lease_connection(write=True) as con:
        now = clock_ms(now_ms)
        result = _owned_run(con, run_id, watchdog_id, epoch, now)
        if not result.ok:
            return result
        con.execute("UPDATE run_leases SET watchdog_id='', watchdog_lease_ms=0, state=?, updated_at=? WHERE run_id=?",
                    (state, now, run_id))
        return LeaseResult(True, _run(con, run_id))


def release_run_lease(store: SqliteBoardStore, run_id: str, watchdog_id: str, expected_epoch: int, *,
                      now_ms: int | None = None) -> LeaseResult[RunLease]:
    return _drop_run(store, run_id, watchdog_id, expected_epoch, "running", now_ms)


def finish_run_lease(store: SqliteBoardStore, run_id: str, watchdog_id: str, expected_epoch: int, state: str, *,
                     now_ms: int | None = None) -> LeaseResult[RunLease]:
    if state not in {"completed", "failed", "cancelled"}:
        raise ValueError("expected terminal state")
    return _drop_run(store, run_id, watchdog_id, expected_epoch, state, now_ms)


def list_orphaned_run_leases(store: SqliteBoardStore, *, now_ms: int | None = None) -> list[RunLease]:
    with store.lease_connection() as con:
        return [RunLease(**r) for r in con.execute(
            "SELECT * FROM run_leases WHERE state='running' AND (watchdog_id='' OR watchdog_lease_ms<=?)", (clock_ms(now_ms),))]


def list_active_run_leases(store: SqliteBoardStore, *, thread_id: str | None = None) -> list[RunLease]:
    with store.lease_connection() as con:
        return [RunLease(**r) for r in con.execute(
            "SELECT * FROM run_leases WHERE state IN ('running','paused') AND (? IS NULL OR thread_id=?)", (thread_id, thread_id))]
