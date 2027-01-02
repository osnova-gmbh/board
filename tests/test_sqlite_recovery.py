"""Disk-backed SQLite snapshot, restart and writer contention checks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

import pytest

from board.db import RevisionConflict, SqliteBoardStore


def test_readonly_paths_keep_literal_uri_characters(tmp_path):
    root = tmp_path / "Local #1 %20 ü"
    repo = SqliteBoardStore(root / "board.db")
    repo.write_state({"threads": {"A": {"id": "A"}}, "count": 42})
    repo.track_pr(root, "org/project", 7, "A", "topic", "base")
    assert repo.read_only_kv(repo.path, "state:count") == "42"
    [(code, body)] = repo.read_thread_bodies_readonly(repo.path)
    assert code == json.loads(body)["id"] == "A"
    history = repo.read_pr_recovery(root / "pr-recovery.sqlite3")
    assert history["org/project", 7]["tid"] == "A"
    assert set(tmp_path.iterdir()) == {root}


def test_abrupt_exit_recovers_committed_wal_and_discards_partial_snapshot(tmp_path):
    script = """
import os, sys
sys.path.insert(0, ".")
from board import config
from board.db import SqliteBoardStore
repo = SqliteBoardStore(config.DATA / "board.db")
with repo._connection() as reader:
    reader.execute("BEGIN")
    assert not reader.execute("SELECT * FROM kv").fetchall()
    repo.write_state({"threads": {"A": {"id": "A"}}, "count": 42})
    with repo._transaction() as writer:
        writer.execute("DELETE FROM threads")
        writer.execute("UPDATE kv SET value_json='0' WHERE key='state:count'")
        writer.execute("PRAGMA cache_size=2")
        writer.execute("INSERT INTO kv(key,rev,value_json) VALUES('partial',1,zeroblob(524288))")
        os._exit(23)
"""
    result = subprocess.run([sys.executable, "-I", "-c", script], cwd=Path(__file__).resolve().parents[1],
                            env=dict(os.environ, BOARD_DATA=str(tmp_path)), timeout=20)
    assert result.returncode == 23
    assert (tmp_path / "board.db-wal").stat().st_size > 32
    repo = SqliteBoardStore(tmp_path / "board.db")
    state = repo.read_state()
    assert state["count"] == 42
    assert state["threads"]["A"]["id"] == "A"
    with closing(sqlite3.connect(repo.path)) as con:
        assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not con.execute("PRAGMA foreign_key_check").fetchall()
        assert not con.execute("SELECT 1 FROM kv WHERE key='partial'").fetchall()
    assert repo.put_thread("A", {"id": "A", "title": "after restart"}, 1) == 2


def test_concurrent_revision_writers_have_one_winner_per_round(tmp_path):
    repo = SqliteBoardStore(tmp_path / "board.db")
    barrier = threading.Barrier(8, timeout=10)

    def compete(index):
        local = SqliteBoardStore(repo.path)
        wins = []
        for revision in range(12):
            barrier.wait()
            try:
                new = local.put_thread("A", {"id": "A", "winner": index}, revision)
            except RevisionConflict:
                continue
            wins.append((new, index))
        return wins

    with ThreadPoolExecutor(8) as pool:
        wins = sorted(pair for group in pool.map(compete, range(8)) for pair in group)
    assert [rev for rev, _ in wins] == list(range(1, 13))
    body, rev = repo.get_thread("A")
    assert (rev, body["winner"]) == wins[-1]


def test_unsupported_schema_rejected_without_changing_journal(tmp_path):
    path = tmp_path / "board.db"
    with closing(sqlite3.connect(path)) as con:
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA user_version=999")
    with pytest.raises(ValueError, match="Unsupported"):
        SqliteBoardStore(path)
    with closing(sqlite3.connect(path)) as con:
        assert con.execute("PRAGMA journal_mode").fetchone() == ("delete",)


def test_replay_pruning_requires_progress(tmp_path):
    repo = SqliteBoardStore(tmp_path / "board.db")
    for size in (0, -1):
        with pytest.raises(ValueError, match="batch"):
            repo.prune_federation_replay(10, batch=size)


def test_launch_demand_reads_one_generation_during_writes(tmp_path):
    repo = SqliteBoardStore(tmp_path / "board.db")

    def write(generation):
        repo.write_state({
            "threads": {"A": {"id": "A", "generation": generation}},
            "messages": [{"id": "m", "thread": "A", "state": "queued", "generation": generation}],
        })

    write(0)
    barrier = threading.Barrier(2, timeout=10)

    def publish():
        for generation in range(1, 41):
            barrier.wait()
            write(generation)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(publish)
        for generation in range(1, 41):
            barrier.wait()
            [thread], [message] = repo.read_only_launch_demand(repo.path)
            observed = json.loads(thread)["generation"]
            assert observed in (generation - 1, generation)
            assert json.loads(message)["generation"] == observed
        future.result()
