from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import TypeVar

from board.daemons import leases as ls, outbox as ob
from board.db import SqliteBoardStore


T = TypeVar("T")


def held(value: T | None) -> T:
    assert value is not None
    return value


def test_additive_schema(tmp_path):
    path = tmp_path / "board.db"
    db = SqliteBoardStore(path)
    tables = {"component_leases", "commands_outbox", "run_leases", "component_epoch_history"}
    with db._connection() as con:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        assert version == 3
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert tables <= {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        con.execute("DROP TABLE component_leases")
        con.execute("DROP TABLE component_epoch_history")
        con.execute("DROP TABLE commands_outbox")
        con.execute("DROP TABLE run_leases")
    for _ in range(2):
        with SqliteBoardStore(path)._connection() as con:
            assert con.execute("PRAGMA user_version").fetchone()[0] == version
            assert tables <= {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_component_fences(tmp_path):
    db = SqliteBoardStore(tmp_path / "board.db")
    assert ls.renew_component_lease(db, "a", 1, 2, 1, 10, now_ms=0).conflict == "lease_not_held"
    for epoch in (1, 2):
        result = ls.acquire_component_lease(db, "a", "server", 1, 2, 10, now_ms=0)
        assert result.ok and held(result.lease).epoch == epoch
    assert ls.acquire_component_lease(db, "a", "server", 1, 3, 10, now_ms=1).conflict == "stale_lease_owner"
    assert ls.renew_component_lease(db, "a", 1, 3, 2, 10, now_ms=1).conflict == "stale_lease_owner"
    assert ls.renew_component_lease(db, "a", 1, 2, 1, 10, now_ms=1).conflict == "fencing_token_mismatch"
    assert held(ls.renew_component_lease(db, "a", 1, 2, 2, 10, now_ms=1).lease).epoch == 3
    assert ls.renew_component_lease(db, "a", 1, 2, 3, 10, now_ms=11).conflict == "lease_expired"
    assert held(ls.acquire_component_lease(db, "a", "server", 1, 3, 10, now_ms=11).lease).epoch == 4
    assert not ls.release_component_lease(db, "a", 1, 2, 3).ok
    assert ls.release_component_lease(db, "a", 1, 3, 4).ok
    assert ls.get_component_lease(db, "a") is None
    assert held(ls.acquire_component_lease(db, "a", "server", 1, 3, 10, now_ms=12).lease).epoch == 5


def test_concurrent_claim(tmp_path):
    db = SqliteBoardStore(tmp_path / "board.db")
    command, created = ob.enqueue_command(db, "dispatch_run", "server", {}, dedupe_key="r", now_ms=0)
    assert created and ob.enqueue_command(db, "dispatch_run", "server", {}, dedupe_key="r") == (command, False)
    barrier = Barrier(2)

    def race(worker):
        other = SqliteBoardStore(db.path)
        barrier.wait(timeout=10)
        return ob.claim_commands(other, "server", worker, now_ms=0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [cmd for batch in pool.map(race, ["a", "b"]) for cmd in batch]
    assert len(winners) == 1
    old = winners[0]
    new = ob.claim_commands(db, "server", old.claimed_by, now_ms=30_000)[0]
    assert new.id == command and new.claim_epoch == 2 and new.attempts == 2
    assert not ob.ack_command(db, command, old.claimed_by, 1, now_ms=30_001)
    assert ob.nack_command(db, command, old.claimed_by, 1, "late", now_ms=30_001) == "stale_claim"
    assert ob.ack_command(db, command, new.claimed_by, 2, now_ms=30_001)
    assert held(ob.get_command(db, command)).status == "done"


def test_retry_delay_and_final_claim_timeout(tmp_path):
    db = SqliteBoardStore(tmp_path / "board.db")
    for _ in range(2):
        assert ob.enqueue_command(db, "cancel_run", "server", {}, max_attempts=2, now_ms=0)[1]
    a, b = ob.claim_commands(db, "server", "w", lease_ms=10, now_ms=0)
    assert ob.nack_command(db, a.id, "w", 1, "busy", retry_delay_ms=10, now_ms=1) == "pending"
    assert not ob.claim_commands(db, "server", "w", now_ms=9)
    assert len(ob.claim_commands(db, "server", "w", lease_ms=10, now_ms=11)) == 2
    assert ob.nack_command(db, a.id, "w", 2, "failed", now_ms=12) == "dead_letter"
    assert not ob.claim_commands(db, "server", "w", now_ms=21)
    assert held(ob.get_command(db, b.id)).status == "dead_letter"
    assert held(ob.get_command(db, a.id)).last_error == "failed"


def test_run_drain_and_takeover(tmp_path):
    db = SqliteBoardStore(tmp_path / "board.db")
    ls.upsert_run_lease(db, "r", "t", "local_cli", "log", now_ms=0)
    assert held(ls.claim_run_lease(db, "r", "w", 10, now_ms=0).lease).watchdog_epoch == 1
    assert not ls.claim_run_lease(db, "r", "other", 10, now_ms=1).ok
    renewed = ls.renew_run_lease(db, "r", "w", 1, 10, log_offset=9, last_event_seq=3, now_ms=2)
    assert held(renewed.lease).watchdog_epoch == 2
    assert ls.release_run_lease(db, "r", "w", 2, now_ms=3).ok
    orphan, = ls.list_orphaned_run_leases(db, now_ms=3)
    assert orphan.state == "running" and orphan.watchdog_lease_ms == 0
    assert held(ls.claim_run_lease(db, "r", "other", 10, now_ms=4).lease).watchdog_epoch == 3
    taken = held(ls.claim_run_lease(db, "r", "new", 10, now_ms=14).lease)
    assert (taken.watchdog_epoch, taken.log_offset, taken.last_event_seq) == (4, 9, 3)
    assert not ls.finish_run_lease(db, "r", "other", 3, "failed", now_ms=15).ok
    assert ls.finish_run_lease(db, "r", "new", 4, "completed", now_ms=15).ok
    assert not ls.list_active_run_leases(db, thread_id="t")
    assert not ls.claim_run_lease(db, "r", "new", 10, now_ms=16).ok
