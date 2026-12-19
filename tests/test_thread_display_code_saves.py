"""Saves across the thread-UUID migration, on real SQLite files.

A Board process that still runs pre-UUID code keeps writing thread rows keyed
by display code and without ``display_id``. Once another opener migrates the
same file, every such write must abort on ``require_display`` and leave the
database untouched, while the UUID save path stores new threads, changed
threads and the ORCH row in one transaction.
"""
import contextlib
import json
import sqlite3
from uuid import UUID

import pytest

from board.db import SqliteBoardStore

# The thread upsert of the pre-UUID save path (schema version 2), verbatim.
PRE_UUID_PUT_THREAD = (
    "INSERT INTO threads (id, rev, status, updated_at, body_json) VALUES (?, 1, ?, ?, ?) "
    "ON CONFLICT(id) DO UPDATE SET rev=threads.rev+1, status=excluded.status, "
    "updated_at=excluded.updated_at, body_json=excluded.body_json WHERE threads.body_json<>excluded.body_json"
)


def pre_uuid_board(path):
    """A schema-2 board.db as the pre-UUID writer leaves it: ORCH, T1 and one message."""
    with contextlib.closing(sqlite3.connect(path)) as con, con:
        con.executescript("""
            CREATE TABLE threads (id TEXT PRIMARY KEY, rev INTEGER NOT NULL, status TEXT, updated_at TEXT,
                                  owner_principal_id TEXT, body_json TEXT NOT NULL);
            CREATE TABLE messages (id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL,
                                   state TEXT, created_at TEXT, body_json TEXT NOT NULL);
            CREATE TABLE permissions (id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL,
                                      state TEXT, created_at TEXT, body_json TEXT NOT NULL);
            CREATE TABLE kv (key TEXT PRIMARY KEY, rev INTEGER NOT NULL, updated_at TEXT, value_json TEXT NOT NULL);
            CREATE TABLE inbox (seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, principal_id TEXT NOT NULL, op TEXT NOT NULL,
                                idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, expires_at TEXT, retain_until TEXT,
                                state TEXT NOT NULL, envelope_json TEXT NOT NULL, receipt_json TEXT NOT NULL, created_at TEXT,
                                recovery_json TEXT, message_id TEXT, UNIQUE(scope, principal_id, op, idempotency_key));
            CREATE TRIGGER inbox_UPDATE BEFORE UPDATE ON inbox WHEN OLD.state='settled'
                BEGIN SELECT RAISE(ABORT, 'immutable'); END;
            CREATE TABLE outbox (delivery_id TEXT PRIMARY KEY, thread_id TEXT);
            INSERT INTO kv VALUES ('@snapshot', 1, NULL, '["threads","messages","permissions"]');
            INSERT INTO kv VALUES ('@writer', 1, NULL, '"live"');
            PRAGMA user_version=2;
        """)
        for code, body in (("ORCH", {"id": "ORCH", "status": "need"}), ("T1", {"id": "T1", "status": "need", "title": "a"})):
            con.execute(PRE_UUID_PUT_THREAD, (code, body["status"], "2026-12-19T18:01:00Z", json.dumps(body)))
        con.execute("INSERT INTO messages VALUES ('m1', 'T1', 0, NULL, '2026-12-19T18:01:26Z', ?)",
                    (json.dumps({"id": "m1", "thread": "T1", "text": "hi"}),))


def dump(path):
    with contextlib.closing(sqlite3.connect(path)) as con:
        return [con.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in ("threads", "messages", "kv")]  # noqa: S608


def test_pre_uuid_thread_writes_abort_on_the_migrated_schema(tmp_path):
    path = tmp_path / "board.db"
    pre_uuid_board(path)
    SqliteBoardStore(path)  # thread-UUID migration by a newer opener
    assert list(tmp_path.glob("board.db.pre-uuid-*.bak"))
    before = dump(path)
    for code, body in (("T1", {"id": "T1", "status": "need", "title": "b"}),  # changed thread
                       ("T2", {"id": "T2", "status": "need"}),               # new thread
                       ("ORCH", {"id": "ORCH", "status": "busy"})):           # the ORCH row
        with contextlib.closing(sqlite3.connect(path)) as con:
            with pytest.raises(sqlite3.IntegrityError, match="missing display code"), con:
                con.execute("INSERT INTO messages VALUES (?, NULL, 1, NULL, NULL, '{}')", (f"m-{code}",))
                con.execute(PRE_UUID_PUT_THREAD, (code, body["status"], "2026-12-19T18:02:51Z", json.dumps(body)))
    # The whole save rolls back: nothing after the migration is persisted.
    assert dump(path) == before


@pytest.mark.parametrize("incremental", [False, True])
def test_uuid_save_path_persists_new_changed_and_orch_threads_after_migration(tmp_path, incremental):
    path = tmp_path / "board.db"
    pre_uuid_board(path)
    store = SqliteBoardStore(path)
    ids = store.thread_ids()
    prev = store.read_state()
    threads = {**prev["threads"],
               "T1": {**prev["threads"]["T1"], "title": "b"},
               "ORCH": {**prev["threads"]["ORCH"], "status": "busy"},
               "T2": {"id": "T2", "status": "need", "reviewOf": "T1"}}
    state = {**prev, "threads": threads,
             "messages": [*prev["messages"], {"id": "m2", "thread": "T2", "text": "new"}]}
    store.write_changes(state, prev if incremental else None, "live")

    reopened = SqliteBoardStore(path)
    after = reopened.read_state()
    assert after["threads"] == threads
    assert [(m["id"], m["thread"]) for m in after["messages"]] == [("m1", "T1"), ("m2", "T2")]
    new_ids = reopened.thread_ids()
    assert {k: new_ids[k] for k in ids} == ids and UUID(new_ids["T2"]).version == 4
    with contextlib.closing(sqlite3.connect(path)) as con:
        assert con.execute("SELECT count(*) FROM threads WHERE display_id IS NULL OR id=display_id").fetchone() == (0,)
        assert dict(con.execute("SELECT display_id, rev FROM threads")) == {"ORCH": 2, "T1": 2, "T2": 1}
        assert con.execute("SELECT thread_id FROM messages WHERE json_extract(body_json, '$.id')='m2'").fetchone() == (new_ids["T2"],)
        stored = json.loads(con.execute("SELECT body_json FROM threads WHERE display_id='T2'").fetchone()[0])
        assert stored["reviewOf"] == new_ids["T1"]
