"""Persistence through real files, including recovery, rotation and HTTP archival."""
import json
import http.cookiejar
import os
import sqlite3
import sys
import threading
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_real_http_lifecycle import BoardCase


class Persistence(BoardCase):
    def setUp(self):
        super().setUp()
        self.path = self.data / "state.json"

    def disk_state(self):
        from board.db import SqliteBoardStore
        return SqliteBoardStore(self.data / "board.db").read_state()

    def test_shadow_parity_checks_each_snapshot(self):
        from board.db import SqliteBoardStore
        with patch.dict(os.environ, BOARD_STORE_SHADOW="1"):
            self.store.flush()
            self.assertEqual(self.disk_state(), self.store.state)
            # A divergent adapter read must fail the configured parity gate.
            with patch.object(SqliteBoardStore, "read_state", return_value={"divergent": True}):
                with self.assertRaisesRegex(ValueError, "differs"):
                    self.store.flush()

    def test_selected_backend_owns_load_save_and_all_core_collections(self):
        from board.db import SqliteBoardStore
        backend_path = self.data / "alternative-backend" / "snapshot.db"
        repository = SqliteBoardStore(backend_path)
        (self.data / "board.db").unlink(missing_ok=True)
        with patch.object(self.store, "board_store", return_value=repository):
            self.store.state.update(permissions=[dict(id="p", thread="T", state="waiting")],
                                    alwaysAllowed={"tools": ["Read"]}, ciWatch={"T": {"rev": 1}}, unknown=[None, "é"])
            self.store.flush()
            self.assertFalse((self.data / "board.db").exists())
            self.assertEqual(self.store.load(), self.store.state)
            self.store.state["threads"]["T"]["title"] = "updated"
            self.store.state["permissions"][0]["state"] = "allowed"
            self.store.state["ciWatch"]["T"]["rev"] = 2
            self.store.state.pop("unknown")
            self.store.flush()
            self.path.write_text('{"threads": {}, "messages": []}', encoding="utf-8")
            reloaded = self.store.load()
            self.assertEqual(reloaded, self.store.state)
            self.assertEqual(SqliteBoardStore(backend_path).read_state(), reloaded)
            self.store.state["permissions"] = []
            self.store.state["threads"] = {}
            self.store.state.pop("ciWatch")
            self.store.flush()
            self.assertEqual(self.store.load(), self.store.state)
            self.assertNotIn("ciWatch", self.store.load())

    def test_round_trip(self):
        self.store.state.update(permissions=[dict(id="p", thread="T", state="allowed")],
                                orchEvents=[dict(thread="T", text="✓")], alwaysAllowed={"Read": True})
        expected = json.loads(json.dumps(self.store.state))
        self.store.save_and_push()
        self.assertEqual(self.disk_state(), expected)
        self.assertEqual(self.store.load(), expected)

    def test_explicit_continuation_preserves_the_finished_record(self):
        from board.db import SqliteBoardStore, export_json, import_json, verify_parity
        self.store.flush()
        message = self.store.state["messages"][0]
        original = json.loads(json.dumps(message))
        thread = self.store.state["threads"]["T"]
        thread.update(goAheads={"orch": {"msg": original["id"], "classes": ["merge-pr"], "at": "original-time"}},
                      saidOnce=[original["id"] + ":push-default"])
        self.store.preserve_finished(message, carry_authority=True)
        self.assertNotEqual(message["id"], original["id"])
        self.assertEqual(message["supersedes"], original["id"])
        self.assertEqual(thread["goAheads"]["orch"], {"msg": message["id"], "classes": ["merge-pr"], "at": "original-time"})
        self.assertEqual(thread["saidOnce"], [original["id"] + ":push-default"])
        message.update(state="queued", text="authorized continuation")
        self.store.flush()
        restarted = self.store.load()
        self.assertEqual(next(m for m in restarted["messages"] if m["id"] == original["id"]),
                         {**original, "retried": message["id"]})
        self.assertEqual(next(m for m in restarted["messages"] if m["id"] == message["id"]), message)
        export = self.data / "export.json"
        export_json(SqliteBoardStore(self.data / "board.db"), export)
        restored = SqliteBoardStore(self.data / "restored.db")
        import_json(restored, export)
        verify_parity(restored, restarted)

    def test_review_continuation_does_not_transfer_authority(self):
        message = self.store.state["messages"][0]
        original_id = message["id"]
        thread = self.store.state["threads"]["T"]
        thread["goAheads"] = {"orch": {"msg": original_id, "classes": ["merge-pr"]}}
        self.store.flush()
        self.store.preserve_finished(message)
        self.assertNotEqual(message["id"], original_id)
        self.assertEqual(thread["goAheads"]["orch"]["msg"], original_id)

    def test_detached_continuation_cannot_change_persisted_history(self):
        self.store.flush()
        before = self.disk_state()
        detached = dict(self.store.state["messages"][0])
        self.store.preserve_finished(detached, carry_authority=True)
        detached["text"] = "detached planning input"
        self.assertNotIn("supersedes", detached)
        self.assertEqual(self.disk_state(), before)

    def test_continuation_cannot_replay_spent_user_consent(self):
        from board import grants
        thread = self.store.state["threads"]["T"]
        thread["id"] = "T"
        message = self.store.state["messages"][0]
        message["text"] = "Email the customer"
        self.assertEqual(grants.user_said(thread, ["real-people"], message["text"], self.store.state["messages"]), ["real-people"])
        thread["goAheads"]["user"]["real-people"]["used"] = "previous-run"
        approvals = json.loads(json.dumps(thread["goAheads"]["user"]))
        said_once = list(thread["saidOnce"])
        self.store.flush()
        for carry in (False, True):
            self.store.preserve_finished(message, carry_authority=carry)
            self.assertEqual(grants.user_said(thread, ["real-people"], message["text"], self.store.state["messages"]), [])
            self.assertEqual(thread["goAheads"]["user"], approvals)
            self.assertEqual(thread["saidOnce"], said_once)
            self.store.flush()

    def test_post_completion_delivery_flags_do_not_rewrite_finished_bodies(self):
        from board import cloudmerge
        message = self.store.state["messages"][0]
        message.update(answer="https://github.com/o/r/pull/1\nMERGE REQUEST: o/r#1 " + "a" * 40, notifyOrch=True)
        self.store.flush()
        with closing(sqlite3.connect(self.data / "board.db")) as connection:
            before = connection.execute("SELECT id, body_json FROM messages ORDER BY id").fetchall()
        # Only external GitHub ownership/merge workers are replaced. Flag
        # publication, the snapshot and SQLite writes remain real.
        with patch.object(cloudmerge, "_attribute_references"), patch.object(cloudmerge, "_work"):
            self.assertTrue(cloudmerge.handle("T", message))
        message.pop("notifyOrch")
        self.store.flush()
        with closing(sqlite3.connect(self.data / "board.db")) as connection:
            self.assertEqual(connection.execute("SELECT id, body_json FROM messages ORDER BY id").fetchall(), before)
        self.assertTrue(self.store.load()["messages"][0]["ownershipChecked"])
        self.assertTrue(self.store.load()["messages"][0]["mergeAsked"])
        self.assertNotIn("notifyOrch", self.store.load()["messages"][0])

    def test_reattachment_preserves_the_committed_cutoff_record(self):
        from board import adopt
        message = self.store.state["messages"][0]
        message.update(state="stopped", answer=self.store.CUT_OFF_ANSWER, answeredAt="2026-01-01T00:00:00Z")
        self.store.state["messages"] = [message]
        self.store.flush()
        original = json.loads(json.dumps(message))
        self.assertIs(adopt._message_of("T"), message)
        self.store.flush()
        restarted = self.store.load()["messages"]
        self.assertEqual(restarted[0], {**original, "retried": message["id"]})
        self.assertEqual(restarted[1]["state"], "running")
        self.assertEqual(restarted[1]["supersedes"], original["id"])

    def test_newest_valid_sibling(self):
        self.store.save_and_push()
        old = self.disk_state()
        (self.data / "board.db").unlink()
        self.path.write_text(json.dumps(old), encoding="utf-8")
        pending = self.data / "state.pending.json"
        new = dict(old, messages=[])
        pending.write_text(json.dumps(new), encoding="utf-8")
        os.utime(self.path, (1000000000, 1000000000))
        self.assertEqual(self.store.load(), new)
        pending.write_text('{"threads":', encoding="utf-8")
        self.assertEqual(self.store.load(), old)
        pending.write_text(json.dumps(new), encoding="utf-8")
        os.utime(pending, (1000000000, 1000000000))
        self.path.write_text("{", encoding="utf-8")
        self.assertEqual(self.store.load(), new)

    def test_clear_archives_only_selected_history(self):
        self.store.state["threads"]["U"] = {"driver": "board"}
        other = dict(self.history[0], thread="U", id="3")
        self.store.state["messages"].append(other)
        self.store.save_and_push()
        self.assertEqual(self.disk_state()["messages"], [*self.history, other])
        self.start_server()
        self.assertEqual(self.api("clear", {"thread": "T"})["archived"], 2)
        archive, = (self.data / "archive").glob("T-*.json")
        self.assertEqual(json.loads(archive.read_text(encoding="utf-8")),
                         {"thread": "T", "ccid": "old", "messages": self.history})
        self.assertEqual(self.disk_state()["messages"], [other])
        self.assertEqual(self.store.load()["messages"], [other])

    def test_finished_guard_and_clear_survive_real_server_restart(self):
        from board.db import FinishedMessageConflict, SqliteBoardStore
        from test_followups_http import request, running, wait_for
        seed = {"threads": {"T05": {"id": "T05", "title": "isolated persistence trial", "driver": "board",
                                     "status": "done", "run": "idle", "cwd": str(self.data), "ccid": "old"}},
                "messages": [{"principal": "unknown", "id": "finished", "thread": "T05", "state": "answered", "text": "request",
                              "answer": "retained report é🙂", "subtitle": "Existing finished summary"}], "permissions": []}
        self.path.write_text(json.dumps(seed), encoding="utf-8")
        (self.data / "settings.json").write_text(json.dumps({"ci_watch": False}), encoding="utf-8")
        with running(self.data) as (url, _):
            repository = SqliteBoardStore(self.data / "board.db")
            before = repository.read_state()
            changed = json.loads(json.dumps(before))
            changed["messages"][0]["answer"] = "replacement"
            changed["threads"]["T05"]["title"] = "must roll back"
            with self.assertRaises(FinishedMessageConflict):
                repository.write_state(changed)
            after = repository.read_state()
            # The real event loop can legitimately update unrelated roll-ups.
            # Neither field changed by the rejected snapshot may be committed.
            self.assertEqual(after["messages"], before["messages"])
            self.assertEqual(after["threads"]["T05"]["title"], before["threads"]["T05"]["title"])
            self.assertIn("T05", request(url, "/api/state")["threads"])
        with running(self.data) as (url, log):
            self.assertEqual(self.disk_state()["messages"], seed["messages"])
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            with opener.open(url + "/login", timeout=5) as response:
                self.assertEqual(response.status, 200)
            clear = urllib.request.Request(url + "/api/clear", data=json.dumps({"thread": "T05"}).encode(),  # noqa: S310 -- isolated loopback server
                                           headers={"Origin": url, "Content-Type": "application/json"})
            with opener.open(clear, timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response), {"ok": True, "archived": 1})
            wait_for(lambda: self.disk_state()["messages"] == [], log)
        with running(self.data) as (url, _):
            self.assertEqual(self.disk_state()["messages"], [])
            self.assertFalse(any(m["thread"] == "T05" for m in request(url, "/api/state")["messages"]))
            archive, = (self.data / "archive").glob("T05-*.json")
            self.assertEqual(json.loads(archive.read_text(encoding="utf-8"))["messages"], seed["messages"])

    def test_flush_and_save_write_zero_bytes_to_state_json(self):
        from test_board_db import fixture_state
        self.store.state = fixture_state()
        for message in self.store.state["messages"]:
            message["principal"] = "unknown"
        self.path.unlink(missing_ok=True)
        self.store.flush()
        self.assertFalse(self.path.exists())
        self.assertFalse(self.store.pending_file().exists())
        self.assertEqual(self.store.load(), self.store.state)
        # Pre-existing legacy state.json stays byte-for-byte untouched on normal saves.
        sentinel = b'{"legacy": true}'
        self.path.write_bytes(sentinel)
        self.store.state["threads"]["T0"]["status"] = "need"
        self.store.save_and_push()
        self.assertEqual(self.path.read_bytes(), sentinel)
        self.assertEqual(self.store.load()["threads"]["T0"]["status"], "need")

    def test_pre_sqlite_backup_and_database_durability(self):
        self.store.save_and_push()
        before = self.disk_state()
        self.store.state["messages"].append(dict(principal="user", id="new", thread="T", state="queued", text="durable"))
        self.store.flush()
        self.assertEqual(self.store.load(), self.store.state)
        self.assertNotEqual(self.store.load(), before)
        self.assertEqual(json.loads((self.data / "state.pre-sqlite.json").read_text(encoding="utf-8")), before)

    def test_compact_cache_without_database_fails_closed(self):
        self.store.save_and_push()
        (self.data / "board.db").unlink()
        self.path.write_text(json.dumps({"threads": {}, "boardStore": "sqlite-v1"}), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "requires board.db"):
            self.store.load()

    def test_decisions_across_month_boundary(self):
        def read(name):
            return [json.loads(line) for line in (self.data / name).read_text(encoding="utf-8").splitlines()]

        with patch.object(self.store, "now", return_value="2025-01-31T23:59:59"):
            for decision in ("first", "second"):
                self.store.log_decision({"thread": "T", "decision": decision})
            before = read("decisions.jsonl")
            self.assertEqual([d["decision"] for d in before], ["first", "second"])
        with patch.object(self.store, "now", return_value="2025-02-01T00:00:00"):
            self.store.log_decision({"thread": "T", "decision": "third"})
            self.assertEqual(read("decisions-2025-01.jsonl"), before)
            after = read("decisions.jsonl")
            self.assertEqual([d["decision"] for d in after], ["third"])
            self.store._load_index()
            self.assertEqual(self.store.recent_decisions("T"), before + after)

    def test_concurrent_saves(self):
        barrier = threading.Barrier(8, timeout=5)

        def save(i):
            barrier.wait()
            for step in range(5):
                with self.store.lock:
                    self.store.state["threads"][str(i)] = {"step": step}
                self.store.save_and_push()

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(save, range(8)))
        saved = self.disk_state()
        self.assertEqual(saved, self.store.state)
        self.assertEqual([saved["threads"][str(i)]["step"] for i in range(8)], [4] * 8)


if __name__ == "__main__":
    unittest.main()
