"""Deleting a thread deletes its content: its message bodies, their view rows and its permission cards, in the
database file itself and after a reload. Only unlinking them (thread_id NULL) kept every body on disk, and the next
load put them back into the state. Real SQLite files, no doubles."""
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from board.db import SqliteBoardStore

SECRET = "the deleted thread's private words"


def _seed(path):
    store = SqliteBoardStore(path)
    store.write_state({
        "threads": {"T1": {"id": "T1", "status": "done"}, "T2": {"id": "T2", "status": "done"}},
        "messages": [{"id": "m1", "thread": "T1", "state": "answered", "text": SECRET, "answer": SECRET},
                     {"id": "m2", "thread": "T1", "state": "answered", "text": "second", "answer": SECRET},
                     {"id": "k1", "thread": "T2", "state": "answered", "text": "kept", "answer": "kept"}],
        "permissions": [{"id": "p1", "thread": "T1", "state": "allowed", "command": SECRET},
                        {"id": "p2", "thread": "T2", "state": "allowed", "command": "kept"}],
    })
    return store


def _raw(path):
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        rows = {t: con.execute(f"SELECT id, thread_id, body_json FROM {t}").fetchall() for t in ("messages", "permissions")}  # noqa: S608
        views = [k for (k,) in con.execute("SELECT key FROM kv WHERE key GLOB '@view:*'")]
    finally:
        con.close()
    return rows, views


def _assert_purged(path):
    rows, views = _raw(path)
    assert [json.loads(r[2])["id"] for r in rows["messages"]] == ["k1"]
    assert [json.loads(r[2])["id"] for r in rows["permissions"]] == ["p2"]
    assert not any(SECRET in r[2] for t in rows.values() for r in t)
    assert views == [v for v in views if v.removeprefix("@view:") in {r[0] for r in rows["messages"]}]
    state = SqliteBoardStore(path).read_state()          # a fresh connection, as after a restart
    assert set(state["threads"]) == {"T2"}
    assert [m["id"] for m in state["messages"]] == ["k1"]
    assert [p["id"] for p in state["permissions"]] == ["p2"]


def test_delete_thread_removes_its_messages_and_cards(tmp_path):
    path = tmp_path / "board.db"
    store = _seed(path)
    assert store.delete_thread("T1") >= 1
    _assert_purged(path)


def test_a_remote_thread_delete_removes_its_messages_and_cards(tmp_path):
    path = tmp_path / "board.db"
    store = _seed(path)
    rev = store.get_thread("T1")[1]
    receipt, replayed = store.apply_remote_command(
        board_id="vps", scope="T1", principal_id="owner", op="thread.delete", request_id="del-1", envelope={},
        expected_rev=rev, expires_at=None)
    assert receipt["ok"] is True and replayed is False
    _assert_purged(path)
