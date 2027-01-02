"""An inbox reservation is released when a received command fails with an unhandled error, so the sender's
SENDER_LIMIT slots never leak into a permanent 429 backend_overloaded. Real HTTP, real SQLite inbox.
Run:  python -I tests/test_receive_releases_admission.py
"""
import http.client
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-receive-admission-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def open_reservations():
    con = sqlite3.connect(TMP / "board.db")
    try:
        return con.execute("SELECT COUNT(*) FROM inbox WHERE state IN ('receiving','pending') AND op<>'deliver'").fetchone()[0]
    finally:
        con.close()


class FailedCommandReleasesAdmission(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"T01": {"id": "T01", "title": "work", "status": "need", "driver": "board",
                                                "cwd": str(TMP), "options": [], "needs": "", "grants": {},
                                                "updated": store.now()}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.addCleanup(setattr, runs, "start_run", runs.start_run)
        runs.start_run = lambda *a, **k: None
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        store.save_and_push = lambda *a, **k: None

    def send(self, text, key):
        return _post("/api/send", {"thread": "T01", "text": text, "by": "you", "via": "typed", "request_id": key})

    def test_more_failures_than_the_sender_limit_never_exhaust_admission(self):
        handler = web.H                  # real_post reloaded web: patch the class the server actually serves
        original = handler._command_result

        def broken(self, *args, **kwargs):
            raise RuntimeError("command failed after admission")

        handler._command_result = broken
        try:
            for i in range(web.SENDER_LIMIT + 1):
                with self.assertRaises((http.client.HTTPException, ConnectionError)):
                    self.send(f"fails {i}", f"fail-{i}")
                self.assertEqual(open_reservations(), 0)
        finally:
            handler._command_result = original
        code, receipt = self.send("accepted after the failures", "after")
        self.assertEqual(code, 200, receipt)
        self.assertNotEqual(receipt, {"error": "backend_overloaded"})
        # the failed request's key is free again too: its retry is admitted rather than held "in flight"
        code, retried = self.send("fails 0", "fail-0")
        self.assertEqual(code, 200, retried)


if __name__ == "__main__":
    unittest.main()
