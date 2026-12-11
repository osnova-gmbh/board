"""A thread whose goal looks reached waits for its own review's verdict as "working", not in "needs you" with accept
buttons (11 Dec: T123 sat there twice-offering "accept as done" while T126 reviewed it). Run:
python -I tests\\test_review_wait.py
"""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-wait-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, reviews, status, store
assert config.DATA == TMP, "tests must never touch the real data folder"


class WaitingForItsReview(unittest.TestCase):
    def setUp(self):
        store.state["threads"] = {
            "T1": {"id": "T1", "title": "x", "status": "need", "run": "idle", "complete": True, "cwd": str(TMP),
                   "needs": "the goal looks reached: accept as done", "options": []},
            "T2": {"id": "T2", "kind": "review", "reviewOf": "T1", "reviewKind": "quality", "run": "running"}}
        store.state["messages"] = []

    def test_spawning_the_review_keeps_it_working(self):
        msg = {"id": "m1", "thread": "T1", "text": "review it", "state": "running", "at": store.now()}
        store.state["messages"].append(msg)
        with mock.patch.object(store, "save_and_push"):
            reviews.spawn_review("T1", msg, "quality")       # T2 is that review, still open: no new thread
        t = store.state["threads"]["T1"]
        self.assertEqual((t["status"], t["waitingReview"]), ("working", "T2"))

    def test_an_answer_while_the_review_is_open_does_not_ask(self):
        t = store.state["threads"]["T1"]
        t["waitingReview"] = "T2"
        msg = {"id": "m2", "thread": "T1", "text": "go", "state": "answered", "at": store.now()}
        store.state["messages"].append(msg)
        self.assertTrue(status.show_need("T1", t, msg))
        self.assertEqual(t["status"], "working")
        store.state["threads"]["T2"]["reviewDone"] = True           # the verdict is back: now it is the user's
        self.assertTrue(status.show_need("T1", t, msg))
        self.assertEqual(t["status"], "need")


if __name__ == "__main__":
    unittest.main()
