"""Storage contracts exercised against real files and independent processes."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import threading
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from board.db import IdempotencyConflict, RevisionConflict, SqliteBoardStore, export_json, import_json, verify_parity


def fixture_state():
    return {
        "threads": {f"T{i}": {"id": f"T{i}", "status": "done", "unknown": [None, "é🙂"]} for i in range(451)},
        "messages": [{"id": f"m{i}", "thread": f"T{i % 451}", "state": "answered",
                      "text": "history é🙂" * 180, "answer": "answer" * 200, "extra": {"nested": [True, None]}}
                     for i in range(3107)],
        "permissions": [{"id": f"p{i}", "thread": f"T{i % 451}", "state": "allowed"} for i in range(1320)],
        "alwaysAllowed": {"tools": ["Read"]}, "batches": {}, "orchRounds": [], "ciWatch": {},
        "unknown": [None, {"empty": []}], "@snapshot": "user data",
    }


def test_large_lossless_round_trip_and_archive(tmp_path):
    source, target = tmp_path / "source.json", tmp_path / "export.json"
    state = fixture_state()
    source.write_text(json.dumps(state), encoding="utf-8")
    store = SqliteBoardStore(tmp_path / "board.db")
    import_json(store, source)
    export_json(SqliteBoardStore(store.path), target)
    assert json.loads(target.read_text(encoding="utf-8")) == state
    state["messages"] = state["messages"][500:]
    state["threads"].pop("T0")  # legacy orphan bodies must survive, too
    state["permissions"][0]["unknown"] = "preserve"
    store.write_state(state)
    verify_parity(store, state)
    with pytest.raises(ValueError, match="differs"):
        verify_parity(store, {})


def test_unchanged_snapshot_does_not_rewrite_finished_rows(tmp_path):
    changes = []

    class CountedStore(SqliteBoardStore):
        @contextmanager
        def _transaction(self):
            with super()._transaction() as con:
                yield con
                changes.append(con.total_changes)

    store = CountedStore(tmp_path / "board.db")
    state = {"threads": {"T": {"title": "before"}},
             "messages": [{"id": "m", "thread": "T", "state": "answered", "text": "immutable"}],
             "permissions": [], "unknown": True}
    store.write_state(state)
    store.write_state(state)
    assert changes[-1] == 0
    state["threads"]["T"]["title"] = "after"
    store.write_state(state)
    assert changes[-1] == 1
    assert store.read_state() == state


def test_cas_across_independent_connections(tmp_path):
    path = tmp_path / "board.db"
    store = SqliteBoardStore(path)
    assert store.put_thread("T", {"title": "before"}, 0) == 1

    def update(i):
        try:
            return SqliteBoardStore(path).put_thread("T", {"title": str(i)}, 1)
        except RevisionConflict as exc:
            assert exc.status == 409
            return "conflict"

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(update, range(8)))
    assert results.count(2) == 1 and results.count("conflict") == 7
    assert store.get_thread("T")[1] == 2


def test_cas_same_value_still_advances_revision(tmp_path):
    store = SqliteBoardStore(tmp_path / "board.db")
    body = {"title": "same"}
    assert store.put_thread("T", body, 0) == 1
    assert store.put_thread("T", body, 1) == 2
    with pytest.raises(RevisionConflict):
        store.put_thread("T", body, 1)


def test_idempotent_receipt_survives_restart(tmp_path):
    path = tmp_path / "board.db"
    first = SqliteBoardStore(path).accept("target", "issuer:subject", "send", "key", {"b": 2, "a": 1}, {"ok": True})
    second = SqliteBoardStore(path).accept("target", "issuer:subject", "send", "key", {"a": 1, "b": 2}, {"ok": False})
    assert first == second == {"ok": True}
    with pytest.raises(IdempotencyConflict) as conflict:
        SqliteBoardStore(path).accept("target", "issuer:subject", "send", "key", {"a": 9}, {})
    assert conflict.value.status == 409 and conflict.value.code == "idempotency_conflict"


def test_process_death_rolls_back_whole_snapshot(tmp_path):
    path = tmp_path / "board.db"
    state = {"threads": {"T": {"title": "before"}}, "messages": [], "permissions": []}
    SqliteBoardStore(path).write_state(state)
    script = '''
import os, sys
from pathlib import Path
from board.db import SqliteBoardStore
class Interrupted(SqliteBoardStore):
    def _put_thread(self, con, tid, body):
        super()._put_thread(con, tid, body)
        os._exit(73)
Interrupted(Path(sys.argv[1])).write_state({"threads": {"T": {"title": "after"}}, "messages": []})
'''
    result = subprocess.run([sys.executable, "-c", script, str(path)], cwd=Path(__file__).resolve().parents[1], check=False)
    assert result.returncode == 73
    assert SqliteBoardStore(path).read_state() == state


def test_open_reader_does_not_block_writer_or_require_replace(tmp_path):
    """Runs on Windows too: held DB file plus an active read snapshot during commit."""
    path = tmp_path / "board.db"
    store = SqliteBoardStore(path)
    before = {"threads": {"T": {"n": 1}}, "messages": [], "permissions": []}
    store.write_state(before)
    reading, resume = threading.Event(), threading.Event()

    class PausedReader(SqliteBoardStore):
        @contextmanager
        def _connection(self):
            with super()._connection() as con:
                def trace(statement):
                    if statement == "SELECT id, body_json FROM threads":
                        reading.set()
                        assert resume.wait(5)
                con.set_trace_callback(trace)
                yield con

    paused = PausedReader(path)
    with path.open("rb") as reader, ThreadPoolExecutor(1) as pool:
        future = pool.submit(paused.read_state)
        try:
            assert reading.wait(5)
            assert store.put_thread("T", {"n": 2}, 1) == 2
            assert reader.read(16)
        finally:
            resume.set()
        assert future.result(timeout=5) == before
    assert SqliteBoardStore(path).get_thread("T") == ({"n": 2}, 2)


def test_sqlite_dialect_is_encapsulated():
    """Architectural AST lint, explicitly required by the persistence migration."""
    root = Path(__file__).resolve().parents[1] / "board"
    forbidden = ("PRAGMA ", "AUTOINCREMENT", "ROWID", "JSON_EXTRACT(")
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if path.name == "db.py" and isinstance(node, ast.ClassDef) and node.name == "SqliteBoardStore":
                continue
            for child in ast.walk(node):
                if isinstance(child, ast.Import):
                    assert all(alias.name != "sqlite3" or path.name == "db.py" for alias in child.names), path
                if isinstance(child, ast.Constant) and isinstance(child.value, str):
                    assert not any(token in child.value.upper() for token in forbidden), (path, child.lineno)
