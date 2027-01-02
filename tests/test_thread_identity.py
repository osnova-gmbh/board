"""UUID persistence and legacy lookup against live SQLite files and HTTP sockets."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import shutil
import threading
import json
import sqlite3
from uuid import UUID, uuid4

import pytest

from board.db import SqliteBoardStore
from http_board import HTTPBoard


def legacy(path):
    with contextlib.closing(sqlite3.connect(path)) as con, con:
        con.executescript("""
            PRAGMA user_version=2;
            CREATE TABLE threads(id TEXT PRIMARY KEY, rev INTEGER, body_json TEXT, status TEXT, updated_at TEXT);
            CREATE TABLE messages(id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER, body_json TEXT);
            CREATE TABLE permissions(id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER, body_json TEXT);
            CREATE TABLE kv(key TEXT PRIMARY KEY, value_json TEXT);
            CREATE TABLE inbox(seq INTEGER PRIMARY KEY, scope TEXT, state TEXT, envelope_json TEXT);
            CREATE TRIGGER inbox_UPDATE BEFORE UPDATE ON inbox WHEN OLD.state='settled'
                BEGIN SELECT RAISE(ABORT,'immutable'); END;
            CREATE TABLE outbox(delivery_id TEXT PRIMARY KEY, thread_id TEXT);
            CREATE TABLE runs(id TEXT PRIMARY KEY, thread_id TEXT, compacted INTEGER);
            INSERT INTO kv VALUES('@snapshot','["threads","messages","permissions"]');
            INSERT INTO threads VALUES('ORCH',1,'{"id":"ORCH"}','need',NULL);
            INSERT INTO messages VALUES('m','T999',0,'{"thread":"T999","text":"T999","answer":"history"}');
            INSERT INTO permissions VALUES('p','T999',0,'{"thread":"T999"}');
            INSERT INTO inbox VALUES(1,'T999','settled','{"thread":"T999"}');
            INSERT INTO outbox VALUES('native:d','T999');
            INSERT INTO outbox VALUES('obx-1','T999');
            CREATE TABLE changes(seq INTEGER PRIMARY KEY, thread_id TEXT);
            INSERT INTO changes VALUES(1,'T999');
            INSERT INTO runs VALUES('r','T999',0);
        """)
        body = {"id": "T999", "branch": "feat/T999", "reviewOf": "ORCH", "probeOf": "ORCH",
                "waitingReview": "ORCH", "waitFor": {"conds": [{"thread": "ORCH"}]},
                "startWhen": {"conds": [{"user_message": "ORCH"}]}}
        con.execute("INSERT INTO threads VALUES('T999',7,?,'need',NULL)", (json.dumps(body),))
        return body


def test_upgrade_backup_reopen_and_immutable_identity(tmp_path):
    path = tmp_path / "board.db"
    body = legacy(path)
    repo = SqliteBoardStore(path)
    ids = repo.thread_ids()
    uid = ids["T999"]
    assert UUID(uid).version == 4 and uid != ids["ORCH"]
    assert repo.get_thread(uid) == repo.get_thread("T999") == (body, 7)
    assert repo.read_state()["messages"][0]["answer"] == "history"
    with contextlib.closing(sqlite3.connect(path)) as con, con:
        for table in ("messages", "permissions", "runs", "inbox"):
            assert con.execute(f"SELECT thread_id FROM {table}").fetchone() == (uid,)  # noqa: S608
        # Native deliveries bind to the local UUID; federation rows keep the peer-visible code.
        assert dict(con.execute("SELECT delivery_id, thread_id FROM outbox")) == {"native:d": uid, "obx-1": "T999"}
        assert con.execute("SELECT thread_id FROM changes").fetchone() == ("T999",)
        persisted = json.loads(con.execute("SELECT body_json FROM threads WHERE id=?", (uid,)).fetchone()[0])
        assert persisted["waitFor"]["conds"][0]["thread"] == ids["ORCH"]
        assert persisted["startWhen"]["conds"][0]["user_message"] == ids["ORCH"]
        assert persisted["reviewOf"] == persisted["probeOf"] == persisted["waitingReview"] == ids["ORCH"]
        assert persisted["branch"] == "feat/T999"
        assert not con.execute("PRAGMA foreign_key_check").fetchall()
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            con.execute("UPDATE threads SET id=? WHERE id=?", (str(uuid4()), uid))
    with pytest.raises(ValueError, match="identity"):
        repo.put_thread(uid, {**body, "uuid": str(uuid4())}, 7)
    assert repo.put_thread(uid, {**body, "title": "renamed"}, 7) == 8
    assert SqliteBoardStore(path).thread_ids() == ids
    backup, = tmp_path.glob("board.db.pre-uuid-*.bak")
    with contextlib.closing(sqlite3.connect(backup)) as con, con:
        assert con.execute("PRAGMA user_version").fetchone() == (2,)
        assert con.execute("SELECT thread_id FROM messages").fetchone() == ("T999",)


def test_concurrent_upgrade_restores_committed_wal_from_single_backup(tmp_path):
    path = tmp_path / "board.db"
    body = legacy(path)
    start = threading.Barrier(6)

    def upgrade():
        start.wait(timeout=10)
        return SqliteBoardStore(path).thread_ids()

    with contextlib.closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE threads SET rev=8 WHERE id='T999'")
        writer.commit()
        # The main file alone still holds revision 7.
        stale = shutil.copyfile(path, tmp_path / "stale.db")
        with contextlib.closing(sqlite3.connect(stale)) as con:
            assert con.execute("SELECT rev FROM threads WHERE id='T999'").fetchone() == (7,)
        with ThreadPoolExecutor(6) as pool:
            futures = [pool.submit(upgrade) for _ in range(6)]
            ids = [f.result(timeout=15) for f in futures]
        assert all(mapping == ids[0] for mapping in ids)
        backup, = tmp_path.glob("board.db.pre-uuid-*.bak")
        restored = shutil.copyfile(backup, tmp_path / "restored.db")

    repo = SqliteBoardStore(restored)
    assert repo.get_thread("T999") == (body, 8)
    assert repo.read_state()["messages"][0]["answer"] == "history"
    with repo._connection() as con:
        assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not con.execute("PRAGMA foreign_key_check").fetchall()


def test_failed_upgrade_rolls_back_schema_and_data(tmp_path):
    path = tmp_path / "board.db"
    legacy(path)
    with contextlib.closing(sqlite3.connect(path)) as con, con:
        con.execute("CREATE TRIGGER blocked BEFORE UPDATE ON messages BEGIN SELECT RAISE(ABORT,'blocked'); END")
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        SqliteBoardStore(path)
    with contextlib.closing(sqlite3.connect(path)) as con, con:
        assert con.execute("PRAGMA user_version").fetchone() == (2,)
        assert "display_id" not in {row[1] for row in con.execute("PRAGMA table_info(threads)")}
        assert con.execute("SELECT id FROM threads WHERE rev=7").fetchone() == ("T999",)
        con.execute("DROP TRIGGER blocked")
    assert UUID(SqliteBoardStore(path).thread_ids()["T999"]).version == 4


class IdentityHTTP(HTTPBoard):
    def prepare_seed(self, seed):
        self.uid = str(uuid4())
        seed["threads"]["T5"].update(uuid=self.uid, displayId="T5")

    def test_aliases_share_admission_and_reopen(self):
        self.request("/api/threads/rename", {"thread": self.uid, "title": "same row"})
        for key in ("T5", self.uid):
            row = json.loads(self.request("/api/threads?thread=" + key)[1])["threads"]["T5"]
            assert (row["title"], row["uuid"], row["displayId"]) == ("same row", self.uid, "T5")
            self.request("/api/send", {"thread": key, "text": "close this", "request_id": "once"}, bearer=True)
        assert self.snapshot()["threads"]["T5"]["status"] == "done"
        self.request("/api/status", {"thread": self.uid, "status": "need", "by": "you"})
        assert self.snapshot()["threads"]["T5"]["status"] == "need"
        with contextlib.closing(sqlite3.connect(self.data / "board.db")) as con, con:
            assert con.execute("SELECT thread_id FROM inbox WHERE idempotency_key='once'").fetchall() == [(self.uid,)]
        restarted = self.evaluate('from board import store; print(json.dumps(store.state["threads"]["T5"]))')
        assert restarted["uuid"] == self.uid
