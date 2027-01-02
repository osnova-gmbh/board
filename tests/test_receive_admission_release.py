"""A command that fails inside POST /api/send still gives back its inbox reservation: over real HTTP and the real SQLite
inbox, more failing sends than SENDER_LIMIT in a row leave no row 'receiving', and the sender's next send is admitted
instead of being refused with 429 backend_overloaded. Also: a continuity order that is not a table by kind reads as
no order instead of raising."""
import http.client
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-receive-release-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, continuity, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"
sys.path.insert(0, str(HERE / "tests"))
import real_post

_post = real_post.poster(web)


def _in_flight() -> int:
    con = sqlite3.connect(TMP / "board.db")
    try:
        return con.execute("SELECT COUNT(*) FROM inbox WHERE state='receiving'").fetchone()[0]
    finally:
        con.close()


class FailingCommandReleasesReservation(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"T5": {"id": "T5", "title": "t", "goal": "g", "cwd": str(TMP), "status": "done",
                                                 "driver": "board", "run": "idle", "options": []}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.started = []            # no agent is ever started: the run launcher records instead
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append(msg)),
                                (agents, "engine_missing", lambda e: "")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)

    def send(self, key):
        try:
            return _post.request("/api/send", {"thread": "T5", "text": "hello " + key, "by": "you", "via": "typed",
                                               "request_id": key})[:2]
        except (http.client.HTTPException, ConnectionError) as exc:   # the handler died mid-request
            return -1, repr(exc)

    def test_unhandled_command_error_releases_the_sender_slot(self):
        original = web.H._command_result

        def broken(handler, *args, **kwargs):
            raise RuntimeError("command failed after admission")

        web.H._command_result = broken
        try:
            for i in range(web.SENDER_LIMIT + 2):
                code, body = self.send(f"fail-{i}")
                self.assertNotEqual(code, 429, body)
                self.assertNotEqual(code, 200, body)
            self.assertEqual(_in_flight(), 0)
        finally:
            web.H._command_result = original
        code, body = self.send("after-failures")
        self.assertNotEqual(code, 429, body)
        self.assertEqual(code, 200, body)
        self.assertEqual(_in_flight(), 0)

    def test_disk_error_in_command_answers_503_and_releases_the_slot(self):
        original = web.H._command_result

        def disk_full(handler, *args, **kwargs):
            raise OSError(28, "No space left on device")

        web.H._command_result = disk_full
        try:
            code, body = self.send("disk-full")
        finally:
            web.H._command_result = original
        self.assertEqual((code, body), (503, {"error": "capacity_unavailable"}))
        self.assertEqual(_in_flight(), 0)


def _row_states() -> list[str]:
    con = sqlite3.connect(TMP / "board.db")
    try:
        return [r[0] for r in con.execute("SELECT state FROM inbox WHERE op='send' ORDER BY seq")]
    finally:
        con.close()


class FailureAfterQueueingReleasesReservation(unittest.TestCase):
    def setUp(self):
        FailingCommandReleasesReservation.setUp(self)

    def test_error_after_the_message_was_queued_leaves_a_row_the_snapshot_settles(self):
        original = web.H._command_result
        queued = []

        def queued_then_failed(handler, body, thread_id, message_text, request_id, repository, seq):
            with store.lock:
                t = store.state["threads"][thread_id]
                before = dict(t)
                msg = {"id": "q" + str(seq), "thread": thread_id, "text": message_text, "principal": "user",
                       "at": store.now(), "state": "queued"}
                store.record_send(repository, seq, msg, before, t, {"ok": True, "id": msg["id"]})
                store.state["messages"].append(msg)
            queued.append(msg)
            raise RuntimeError("command failed after its message was queued")

        web.H._command_result = queued_then_failed
        try:
            code, body = FailingCommandReleasesReservation.send(self, "queued-then-failed")
        finally:
            web.H._command_result = original
        self.assertNotEqual(code, 200, body)
        self.assertEqual(_in_flight(), 0)
        self.assertEqual(_row_states()[-1], "pending")     # still accepted: its message is in the queue
        with store.lock:
            queued[0]["state"] = "done"                    # the message was handled
        store.save_and_push(tids=("T5",))
        self.assertEqual(_row_states()[-1], "settled")     # the sender's slot is free again without a restart


class ContinuityOrderShape(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, continuity, "settings", continuity.settings)

    def test_order_that_is_not_a_table_by_kind_is_no_order(self):
        for shape in (["claude", "codex"], "claude", 3, None, {"work": "claude"}):
            continuity.settings = lambda shape=shape: {"enabled": True, "order": shape}
            self.assertEqual(continuity.order("work"), [], json.dumps(shape))

    def test_order_by_kind_still_reads(self):
        continuity.settings = lambda: {"enabled": True, "order": {"review": ["claude"]}}
        self.assertEqual(continuity.order("review"), ["claude"])


if __name__ == "__main__":
    unittest.main()
