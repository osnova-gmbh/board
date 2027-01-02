"""Storage contracts exercised against real files and independent processes."""
import ast
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import threading
import os
import sqlite3
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from board.db import CapacityError, FinishedMessageConflict, IdempotencyConflict, RevisionConflict, SqliteBoardStore, export_json, import_json, verify_parity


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


@pytest.mark.parametrize("field,value", [("text", "replacement request"), ("answer", "replacement report"),
                                        ("state", "queued"), ("thread", "U"), ("unknown", {"changed": True}), ("unknown", 1)])
@pytest.mark.parametrize("finished", ["answered", "failed", "stopped", "deleted"])
def test_finished_content_rejected_atomically_across_process_restart(tmp_path, field, value, finished):
    path = tmp_path / "board.db"
    original = {"threads": {"T": {"title": "before"}, "U": {}},
                "messages": [{"id": "m", "thread": "T", "state": finished,
                              "answeredAt": "2026-01-01T00:00:00Z", "text": "request", "answer": "report", "unknown": True}],
                "permissions": [], "ciWatch": {"before": True}}
    store = SqliteBoardStore(path)
    store.write_state(original)
    with sqlite3.connect(path) as con:
        persisted = con.execute("SELECT id, body_json FROM messages").fetchall()
    changed = copy.deepcopy(original)
    changed["threads"]["T"]["title"] = "must roll back"
    changed["ciWatch"] = {"must": "roll back"}
    changed["messages"][0][field] = value
    with pytest.raises(FinishedMessageConflict, match="cannot be changed"):
        store.write_state(changed)
    # A new interpreter reopens the actual database, not an in-memory cache.
    exported = tmp_path / "restarted.json"
    subprocess.run([sys.executable, "-m", "board.db", "export", str(path), str(exported)], check=True)
    assert json.loads(exported.read_text(encoding="utf-8")) == original
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT id, body_json FROM messages").fetchall() == persisted


def test_finished_projection_reorder_archive_and_export_are_lossless(tmp_path):
    path = tmp_path / "board.db"
    store = SqliteBoardStore(path)
    state = {"threads": {"T": {}}, "messages": [
        {"id": "a", "thread": "T", "state": "answered", "answer": "é🙂", "live": "old", "summarizing": True},
        {"id": "b", "thread": "T", "state": "failed", "answer": "failed"}], "permissions": [],
        "@message_views": "legacy user key"}
    store.write_state(state)
    with sqlite3.connect(path) as con:
        rows = con.execute("SELECT id, seq, body_json FROM messages ORDER BY id").fetchall()
    state["messages"].reverse()
    state["messages"][0]["dropped"] = "2026-01-01T00:00:00Z"
    completed = state["messages"][1]
    completed.pop("live")
    completed.pop("summarizing")
    completed.update(summary="late summary", title="title", buttons=[{"label": "next"}],
                     options=[{"label": "T01: go", "text": "Send T01: go"}])
    store.write_state(state)
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT id, seq, body_json FROM messages ORDER BY id").fetchall() == rows
    export = tmp_path / "full.json"
    export_json(SqliteBoardStore(path), export)
    restored = SqliteBoardStore(tmp_path / "restored.db")
    import_json(restored, export)
    verify_parity(restored, state)
    # Removing archived history remains supported and the remaining row is unchanged.
    state["messages"] = state["messages"][1:]
    store.write_state(state)
    verify_parity(SqliteBoardStore(path), state)
    state["messages"] = []
    store.write_state(state)
    verify_parity(SqliteBoardStore(path), state)


def test_queued_edits_and_completion_remain_supported(tmp_path):
    store = SqliteBoardStore(tmp_path / "board.db")
    state = {"threads": {}, "messages": [{"id": "q", "state": "queued", "text": "before"}]}
    store.write_state(state)
    state["messages"][0]["text"] = "edited"
    store.write_state(state)
    state["messages"][0].update(state="answered", answer="finished")
    store.write_state(state)
    verify_parity(SqliteBoardStore(store.path), state)


def test_existing_v1_rows_are_guarded_without_a_projection(tmp_path):
    path = tmp_path / "board.db"
    store = SqliteBoardStore(path)
    state = {"threads": {}, "messages": [{"id": "m", "state": "answered", "text": "legacy"}]}
    store.write_state(state)
    with sqlite3.connect(path) as con:
        con.execute("DELETE FROM kv WHERE key=?", ("@message_views",))
    verify_parity(SqliteBoardStore(path), state)
    changed = copy.deepcopy(state)
    changed["messages"][0]["text"] = "replacement"
    with pytest.raises(FinishedMessageConflict):
        SqliteBoardStore(path).write_state(changed)
    verify_parity(SqliteBoardStore(path), state)
    store.write_state(state)
    verify_parity(SqliteBoardStore(path), state)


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
    SqliteBoardStore(path)
    initial = path.read_bytes()
    script = '''
import json, os, sqlite3, sys
from pathlib import Path
from board.db import SqliteBoardStore
class Interrupted(SqliteBoardStore):
    def _put_thread(self, con, tid, body, ids):
        super()._put_thread(con, tid, body, ids)
        os._exit(73)
path = Path(sys.argv[1])
# Pin the original snapshot so the committed state cannot be checkpointed.
reader = sqlite3.connect(path)
reader.execute("BEGIN")
assert reader.execute("SELECT COUNT(*) FROM threads").fetchone() == (0,)
SqliteBoardStore(path).write_state(json.loads(sys.argv[2]))
Interrupted(path).write_state({"threads": {"T": {"title": "after"}}, "messages": []})
'''
    result = subprocess.run([sys.executable, "-c", script, str(path), json.dumps(state)],
                            cwd=Path(__file__).resolve().parents[1], timeout=30, check=False)
    assert result.returncode == 73
    assert path.read_bytes() == initial
    assert (tmp_path / "board.db-wal").stat().st_size > 32
    assert SqliteBoardStore(path).read_state() == state


def test_wal_upgrade_waits_for_reserved_writer(tmp_path):
    path = tmp_path / "board.db"
    attempting = threading.Event()

    class ObservedStore(SqliteBoardStore):
        @contextmanager
        def _connection(self):
            with super()._connection() as con:
                def trace(statement):
                    if statement == "PRAGMA journal_mode=WAL":
                        attempting.set()
                con.set_trace_callback(trace)
                yield con

    with ThreadPoolExecutor(1) as pool:
        writer = sqlite3.connect(path)
        try:
            writer.execute("CREATE TABLE prior(value)")
            writer.execute("INSERT INTO prior VALUES (42)")
            future = pool.submit(ObservedStore, path)
            assert attempting.wait(5)
            assert not future.done()
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
            writer.commit()
        finally:
            writer.close()
        with future.result(timeout=10)._connection() as con:
            assert con.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert con.execute("SELECT value FROM prior").fetchone() == (42,)


def test_busy_writers_leave_no_partial_state_and_can_retry(tmp_path):
    path = tmp_path / "board.db"
    store = SqliteBoardStore(path)
    store.put_thread("T", {"n": 1}, 0)
    with ThreadPoolExecutor(4) as pool, store._transaction() as holder:
        holder.execute("UPDATE threads SET rev=99")
        attempts = [pool.submit(store.put_thread, "T", {"n": i}, 1) for i in range(2, 6)]
        assert store.get_thread("T") == ({"n": 1}, 1)
        for attempt in attempts:
            with pytest.raises(OSError) as exc:
                attempt.result(timeout=10)
            assert exc.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_BUSY
        holder.rollback()
    assert store.put_thread("T", {"n": 6}, 1) == 2
    assert SqliteBoardStore(path).get_thread("T") == ({"n": 6}, 2)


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
        if path.parent.name in ("runners", "gates"):     # the separate programs, outside board/ when this lint was written
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if path.name == "db.py" and isinstance(node, ast.ClassDef) and node.name == "SqliteBoardStore":
                continue
            for child in ast.walk(node):
                if isinstance(child, ast.Import):
                    assert all(alias.name != "sqlite3" or path.name == "db.py" for alias in child.names), path
                if isinstance(child, ast.ImportFrom):
                    assert child.module != "sqlite3" or path.name == "db.py", path
                if isinstance(child, ast.Constant) and isinstance(child.value, str):
                    assert not any(token in child.value.upper() for token in forbidden), (path, child.lineno)


@pytest.mark.parametrize("include_messages", [False, True])
def test_compact_cache_import_preserves_existing_database(tmp_path, include_messages):
    store = SqliteBoardStore(tmp_path / "board.db")
    original = {"threads": {"T": {}}, "messages": [{"id": "m", "thread": "T", "text": "keep"}], "permissions": []}
    store.write_state(original)
    cache = {"threads": {}, "boardStore": "sqlite-v1"}
    if include_messages:
        cache["messages"] = []
    source = tmp_path / "cache.json"
    source.write_text(json.dumps(cache), encoding="utf-8")
    with pytest.raises(ValueError, match="compact"):
        import_json(store, source)
    assert SqliteBoardStore(store.path).read_state() == original


def test_cli_round_trip_verify_and_rejected_cache(tmp_path):
    root = Path(__file__).resolve().parents[1]
    path, source, target = tmp_path / "board.db", tmp_path / "full.json", tmp_path / "export.json"
    state = {"threads": {}, "messages": [{"id": "m", "text": "é🙂"}], "permissions": [], "extra": [None, True]}
    source.write_text(json.dumps(state), encoding="utf-8")

    def cli(operation, file):
        return subprocess.run([sys.executable, "-m", "board.db", operation, str(path), str(file)],
                              cwd=root, env={**os.environ, "BOARD_DATA": str(tmp_path)}, capture_output=True, text=True, check=False)

    assert cli("import", source).returncode == 0
    assert cli("export", target).returncode == 0
    assert json.loads(target.read_text(encoding="utf-8")) == state
    assert cli("verify", target).returncode == 0
    source.write_text(json.dumps({"threads": {}, "boardStore": "sqlite-v1"}), encoding="utf-8")
    rejected = cli("import", source)
    assert rejected.returncode != 0 and "compact" in rejected.stderr
    assert SqliteBoardStore(path).read_state() == state
    target.write_text("{}", encoding="utf-8")
    assert cli("verify", target).returncode != 0


def test_newer_schema_is_rejected_without_changing_records(tmp_path):
    path = tmp_path / "board.db"
    store = SqliteBoardStore(path)
    store.write_state({"threads": {}, "messages": []})
    with sqlite3.connect(path) as con:
        con.execute("PRAGMA user_version=4")
    with pytest.raises(ValueError, match="Unsupported Board database schema 4"):
        SqliteBoardStore(path)
    with sqlite3.connect(path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 4
        assert con.execute("SELECT COUNT(*) FROM kv").fetchone()[0] > 0


def test_inbox_receipt_survives_snapshot_replacement(tmp_path):
    path = tmp_path / "board.db"
    store = SqliteBoardStore(path)
    envelope, receipt = {"op": "send"}, {"accepted": True}
    store.accept("target", "principal", "send", "key", envelope, receipt)
    for state in ({"threads": {"T": {}}, "messages": []}, {"threads": {}, "messages": [], "extra": True}):
        store.write_state(state)
        assert store.read_state() == state
    reopened = SqliteBoardStore(path)
    assert reopened.accept("target", "principal", "send", "key", envelope, {"accepted": False}) == receipt
    with pytest.raises(IdempotencyConflict):
        reopened.accept("target", "principal", "send", "key", {"op": "changed"}, {})


def test_core_schema_and_connection_configuration(tmp_path):
    store = SqliteBoardStore(tmp_path / "board.db")
    with store._connection() as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert con.execute("PRAGMA user_version").fetchone()[0] == 3
        tables = {name for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == {"threads", "messages", "permissions", "kv", "principals", "capability_grants",
                          "inbox", "outbox", "changes", "remote_threads", "audit_events", "runs", "fleet_machines",
                          "fleet_autoscale_state", "fleet_decisions", "fleet_drains", "fleet_snapshots", "sqlite_sequence",
                          "lifecycle_events", "federation_replay_cache", "resources", "policy_rules", "resource_grants", "result_cards",
                          "supervisor_handover", "component_leases", "component_epoch_history", "commands_outbox",
                          "run_leases"}
        runs_columns = {row[1]: row[2] for row in con.execute("PRAGMA table_info(runs)")}
        assert runs_columns["id"] == "TEXT" and runs_columns["payload_json"] == "TEXT"
        assert runs_columns["thread_hash"] == "TEXT" and runs_columns["rev"] == "INTEGER"
        assert runs_columns["compacted"] == "INTEGER"
        indexes = {name for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='runs'")}
        assert {"runs_active_thread", "runs_thread_kind_state", "runs_thread_hash_kind",
                "runs_thread_run", "runs_thread_message", "runs_compact_due"} <= indexes
        assert con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name <> 'lifecycle_events'").fetchone()[0] == 9
        lifecycle_triggers = {name for name, in con.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='lifecycle_events'"
        )}
        assert lifecycle_triggers == {"lifecycle_no_update", "lifecycle_no_delete"}
        for table in ("threads", "messages", "permissions"):
            columns = {row[1]: row[2] for row in con.execute(f"PRAGMA table_info({table})")}
            assert columns["id"] == "TEXT" and columns["body_json"] == "TEXT"
        columns = {row[1]: row[2] for row in con.execute("PRAGMA table_info(threads)")}
        assert columns["rev"] == "INTEGER" and columns["updated_at"] == "TEXT"
        columns = {row[1]: row[2] for row in con.execute("PRAGMA table_info(messages)")}
        assert columns["seq"] == "INTEGER" and columns["created_at"] == "TEXT"
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO principals (principal_id, issuer, subject) VALUES ('p1','issuer','subject'), ('p2','issuer','subject')")


def test_escaped_surrogates_export_losslessly_through_api_and_cli(tmp_path):
    root = Path(__file__).resolve().parents[1]
    path, source, target = tmp_path / "board.db", tmp_path / "input.json", tmp_path / "export.json"
    state = {"threads": {"T": {"title": chr(0xdfff)}},
             "messages": [{"id": "m", "thread": "T", "text": chr(0xd800) + "é🙂"}],
             "permissions": [], "extra": chr(0xdc00)}
    source.write_text(json.dumps(state), encoding="utf-8")
    repository = SqliteBoardStore(path)
    import_json(repository, source)
    target.write_text("previous export", encoding="utf-8")
    export_json(repository, target)
    assert json.loads(target.read_text(encoding="utf-8")) == state
    target.write_text("previous export", encoding="utf-8")
    result = subprocess.run([sys.executable, "-m", "board.db", "export", str(path), str(target)],
                            cwd=root, env={**os.environ, "BOARD_DATA": str(tmp_path)},
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(target.read_text(encoding="utf-8")) == state
    second = SqliteBoardStore(tmp_path / "restored.db")
    import_json(second, target)
    assert second.read_state() == state


def test_export_write_failure_preserves_previous_file_and_cleans_temporary(tmp_path, monkeypatch):
    repository = SqliteBoardStore(tmp_path / "board.db")
    repository.write_state({"threads": {}, "messages": []})
    target = tmp_path / "export.json"
    original = b'{"previous": true}'
    target.write_bytes(original)

    def fail_sync(fd):
        raise OSError("simulated full disk")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="full disk"):
        export_json(repository, target)
    assert target.read_bytes() == original
    assert list(tmp_path.glob("export.json.*.tmp")) == []


def test_inbox_recovery_limits_and_immutable_settlement(tmp_path):
    store = SqliteBoardStore(tmp_path / "board.db")
    msg = {"id": "m", "thread": "T", "state": "queued"}
    request = ("T", "peer:A", "send", "k", {"text": "test"}, 1, 1)
    seq = store.reserve(*request)
    assert isinstance(seq, int)
    store.enqueue(seq, {"message": msg}, {"id": "m"})
    store = SqliteBoardStore(store.path)
    store.recover_reservations()
    store.write_state({"threads": {}, "messages": []})  # older snapshot
    assert store.recover_queue() == [{"message": msg}]
    assert store.reserve(*request) == {"id": "m"}
    for sender, status in (("peer:A", 429), ("peer:B", 503)):
        with pytest.raises(CapacityError) as exc:
            store.reserve("ORCH", sender, "send", "new", {}, 1, 1)
        assert exc.value.status == status
    store.write_state({"threads": {"T": {}}, "messages": [msg]})
    assert store.recover_queue() == []
    msg.update(state="answered")
    store.write_state({"threads": {"T": {}}, "messages": [msg]})
    assert isinstance(store.reserve("T", "peer:A", "send", "new", {}, 1, 1), int)
    with sqlite3.connect(store.path) as con:
        for sql in ("UPDATE inbox SET state='pending' WHERE seq=?", "DELETE FROM inbox WHERE seq=?"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                con.execute(sql, (seq,))


def test_audit_hash_and_guards(tmp_path):
    import hashlib
    from board.db import canonical

    store = SqliteBoardStore(tmp_path / "board.db")
    event = store.event("T", "relay:assistant", "run.finished", "r", "m", {"model": "x"}, "browser:owner")
    digest = event.pop("record_hash")
    assert hashlib.sha256(canonical(event).encode()).hexdigest() == digest
    with sqlite3.connect(store.path) as con:
        assert con.execute("SELECT actor_principal_id, effective_principal_id, record_hash FROM audit_events").fetchone() == (
            "relay:assistant", "browser:owner", digest)
        for sql in ("UPDATE audit_events SET kind='other'", "DELETE FROM audit_events"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                con.execute(sql)


def test_concurrent_reservations_cannot_oversubscribe(tmp_path):
    store = SqliteBoardStore(tmp_path / "board.db")
    barrier = threading.Barrier(8)

    def send(i):
        barrier.wait()
        try:
            return store.reserve("T", f"peer:{i}", "send", "id", {}, 2, 3)
        except CapacityError as exc:
            return exc.code

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(send, range(8)))
    assert results.count("capacity_unavailable") == 5
    assert {r for r in results if isinstance(r, int)} == {1, 2, 3}


def test_migrate_v1_receipt(tmp_path):
    path = tmp_path / "board.db"
    with sqlite3.connect(path) as con:
        con.executescript("""
            CREATE TABLE inbox(seq INTEGER PRIMARY KEY, scope TEXT, principal_id TEXT, op TEXT, idempotency_key TEXT,
                               request_hash TEXT, expires_at TEXT, retain_until TEXT, state TEXT, envelope_json TEXT,
                               receipt_json TEXT, created_at TEXT, UNIQUE(scope,principal_id,op,idempotency_key));
            CREATE TABLE audit_events(seq INTEGER PRIMARY KEY);
            INSERT INTO inbox(seq,scope,principal_id,op,idempotency_key,request_hash,state,envelope_json,receipt_json)
              VALUES (1,'T','peer:A','send','k','44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'settled','{}','{"ok":true}');
            PRAGMA user_version=1;
        """)
    assert SqliteBoardStore(path).reserve("T", "peer:A", "send", "k", {}, 1, 1) == {"ok": True}
    with sqlite3.connect(path) as con, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        con.execute("DELETE FROM inbox")
