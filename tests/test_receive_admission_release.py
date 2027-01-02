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
