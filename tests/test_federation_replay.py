"""Durable federation anti-replay: concurrency, restart survival and TTL pruning on real SQLite."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import time

from board import db
from board.federation_crypto import ReplayCache


def _store(tmp_path: Path) -> db.SqliteBoardStore:
    return db.SqliteBoardStore(tmp_path / "board.sqlite3")


def test_schema_has_composite_key_and_expiry_index(tmp_path: Path) -> None:
    store = _store(tmp_path)
    con = sqlite3.connect(store.path)
    try:
        cols = {r[1]: r[5] for r in con.execute("PRAGMA table_info(federation_replay_cache)")}
        assert cols["sender_id"] and cols["msg_id"] and not cols["expires_at"]
        idx = [r[1] for r in con.execute("PRAGMA index_list(federation_replay_cache)")]
        assert "federation_replay_cache_expires" in idx
    finally:
        con.close()


def test_replay_is_refused_and_expiry_reclaims(tmp_path: Path) -> None:
    cache = ReplayCache(_store(tmp_path), ttl=10, prune_interval=1e9)
    assert cache.claim("k.00000001", "n" * 20, now=100.0)
    assert not cache.claim("k.00000001", "n" * 20, now=105.0)
    assert cache.claim("k.00000002", "n" * 20, now=105.0)  # different sender, same msg id
    assert cache.claim("k.00000001", "n" * 20, now=110.0)  # expired, reclaimed without pruning


def test_replay_protection_survives_restart(tmp_path: Path) -> None:
    now = time.time()
    first = ReplayCache(_store(tmp_path))
    assert first.claim("k.00000001", "a" * 20, now=now)
    restarted = ReplayCache(_store(tmp_path))
    assert not restarted.claim("k.00000001", "a" * 20, now=now + 1)


def test_prune_removes_only_expired_rows(tmp_path: Path) -> None:
    store = _store(tmp_path)
    cache = ReplayCache(store, ttl=10, prune_interval=1e9)
    for i in range(1200):
        assert cache.claim("k.00000001", f"old{i:016d}", now=100.0)
    assert cache.claim("k.00000001", "live" + "0" * 16, now=200.0)
    assert cache.prune(now=150.0) == 1200
    con = sqlite3.connect(store.path)
    try:
        assert con.execute("SELECT COUNT(*) FROM federation_replay_cache").fetchone()[0] == 1
    finally:
        con.close()
    assert not cache.claim("k.00000001", "live" + "0" * 16, now=201.0)


def test_background_prune_runs_off_the_claim_path(tmp_path: Path) -> None:
    store = _store(tmp_path)
    cache = ReplayCache(store, ttl=1, prune_interval=0.0)
    assert cache.claim("k.00000001", "x" * 20, now=10.0)
    deadline = time.time() + 10
    tick = 0
    while time.time() < deadline:
        tick += 1
        assert cache.claim("k.00000001", f"t{tick:019d}", now=20.0 + tick * 0.0001)
        con = sqlite3.connect(store.path)
        try:
            gone = con.execute(
                "SELECT COUNT(*) FROM federation_replay_cache WHERE msg_id = ?", ("x" * 20,)
            ).fetchone()[0] == 0
        finally:
            con.close()
        if gone:
            return
        time.sleep(0.05)
    raise AssertionError("expired rows were not pruned in the background")


def test_no_entry_ceiling_and_1000_msgs_per_second_across_threads(tmp_path: Path) -> None:
    cache = ReplayCache(_store(tmp_path), ttl=600)
    total, workers = 12000, 16  # beyond the former 8192-entry cap
    ids = [f"{i:020d}" for i in range(total)]
    start = time.perf_counter()
    with ThreadPoolExecutor(workers) as pool:
        first = list(pool.map(lambda m: cache.claim("k.00000001", m), ids))
    elapsed = time.perf_counter() - start
    assert all(first), "every distinct message must be accepted, with no cache ceiling"
    assert total / elapsed >= 1000, f"{total / elapsed:.0f} msg/s"
    # Each message raced by many threads has exactly one winner.
    dup = [f"dup{i:017d}" for i in range(300)]
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(lambda m: cache.claim("k.00000001", m), [m for m in dup for _ in range(8)]))
    assert sum(results) == len(dup)
    with ThreadPoolExecutor(workers) as pool:
        assert not any(pool.map(lambda m: cache.claim("k.00000001", m), ids))
