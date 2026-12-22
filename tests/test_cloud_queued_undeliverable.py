"""A message queued to a Claude cloud thread whose run has ended, and that the board will not start, is reported once:
never kept without a word. The board's own queue sweep (runs.sweep_queue) on an isolated BOARD_DATA, its decision log
read back. Run: python -I -m pytest tests/test_cloud_queued_undeliverable.py -q"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-queued-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import cloudend, config, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"

UNRESOLVED = ("Cloud request unresolved: the remote turn may still be running. Submission is blocked until a "
              "supported observer verifies a matching remote result.")


def stamp(ago_s):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class QueuedToACloudThread(unittest.TestCase):
    def setUp(self):
        self.saved = (dict(store.state["threads"]), list(store.state["messages"]))
        self.addCleanup(self.restore)
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()          # each case reads only its own report lines
        base = {"engine": "claude", "cloud": True, "cloudProvider": "claude", "cwd": str(TMP), "run": "idle",
                "driver": "board", "updated": stamp(600)}
        store.state["threads"] = {
            "T5": {"id": "T5", "title": "done cloud", "status": "done", "cloudSid": "session_01T5", **base},
            "T6": {"id": "T6", "title": "unresolved", "status": "need", "needs": UNRESOLVED, "cloudSid": "session_01T6",
                   **base},
            "T7": {"id": "T7", "title": "local and done", "status": "done", "engine": "claude", "cwd": str(TMP),
                   "run": "idle", "driver": "board", "updated": stamp(600)},
        }
        store.state["messages"] = [
            {"id": "q5", "thread": "T5", "state": "queued", "text": "Orchestrator: cancel the pull request",
             "principal": "orchestrator", "by_orch": True, "at": stamp(300)},
            {"id": "q6", "thread": "T6", "state": "queued", "text": "Orchestrator: stop pushing",
             "principal": "orchestrator", "by_orch": True, "at": stamp(300)},
            {"id": "q7", "thread": "T7", "state": "queued", "text": "Orchestrator: a notice",
             "principal": "orchestrator", "by_orch": True, "at": stamp(300)},
            {"id": "q8", "thread": "T5", "state": "queued", "text": "too new to judge", "principal": "orchestrator",
             "at": stamp(0)},
        ]

    def restore(self):
        store.state["threads"], store.state["messages"] = self.saved

    def msg(self, mid):
        return next(m for m in store.state["messages"] if m["id"] == mid)

    def reported(self, tid):
        return [d for d in store.recent_decisions(tid, 50) if d.get("decision") == "queued-undeliverable"]

    def test_a_done_cloud_thread_s_queued_message_fails_once_with_the_reason(self):
        runs.sweep_queue()
        runs.sweep_queue()
        q5 = self.msg("q5")
        self.assertEqual(q5["state"], "failed")
        self.assertTrue(q5["answer"].startswith("not delivered: T5 is done"), q5["answer"])
        [row] = self.reported("T5")
        self.assertEqual((row["ref"], row["kept"]), ("q5", False))
        self.assertEqual(self.msg("q8")["state"], "queued")         # queued just now: the sweep waits for it first

    def test_an_unresolved_cloud_request_keeps_its_message_and_says_so_once(self):
        runs.sweep_queue()
        runs.sweep_queue()
        q6 = self.msg("q6")
        self.assertEqual(q6["state"], "queued")
        self.assertIn("cloud request is unresolved", q6["undeliverable"])
        [row] = self.reported("T6")
        self.assertEqual((row["ref"], row["kept"]), ("q6", True))

    def test_a_local_thread_and_an_order_to_a_done_cloud_thread_are_left_to_the_queue(self):
        self.msg("q5")["principal"] = "user"                       # the user's own message reopens the thread
        self.assertEqual(cloudend.report_queued(runs.SWEEP_AFTER), ["q6"])
        self.assertEqual((self.msg("q5")["state"], self.msg("q7")["state"]), ("queued", "queued"))
        self.assertNotIn("undeliverable", self.msg("q7"))


if __name__ == "__main__":
    unittest.main()
