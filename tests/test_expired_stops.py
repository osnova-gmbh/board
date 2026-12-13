"""A stop the board or the orchestrator owns whose clock ran out reaches the review round (board/effective.py,
rounds.thread_items), and a stop with time left is left alone as before. 13 Dec: 28 threads sat on an orchestrator hold
for up to 40 hours, and no round listed them.
Run:  python -I tests\test_expired_stops.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-expired-stops-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, rounds, store
assert config.DATA == TMP, "tests must never touch the real data folder"


def stamp(hours_ago=0.0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours_ago * 3600))


class ExpiredStops(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.procs.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})

    def items(self, **fields):
        t = {"id": "T1", "title": "x", "status": "need", "needs": "", "run": "idle", "updated": stamp(40), "cwd": str(TMP), **fields}
        store.state["threads"]["T1"] = t
        return rounds.thread_items("T1", t, time.time())

    def hold(self, hours, by="orchestrator"):
        return {"why": "kept for the judge", "by": by, "at": stamp(hours), "stop": False}

    def test_an_orchestrator_hold_past_a_day_is_listed(self):
        got = self.items(hold=self.hold(30))
        self.assertEqual([k for k, _ in got], ["expired"])
        self.assertIn("ran out of time", got[0][1])
        self.assertIn("kept for the judge", got[0][1])

    def test_a_hold_with_time_left_is_left_alone(self):
        self.assertIsNone(self.items(hold=self.hold(5)))

    def test_the_users_own_hold_is_not_the_orchestrators_to_hear(self):
        self.assertIsNone(self.items(hold=self.hold(24 * 5, by="user")))

    def test_a_park_on_something_outside_past_a_day_is_listed_once_per_signature(self):
        t = {"note": "waits for something outside", "at": stamp(30), "on": "outside"}
        first = self.items(parked=t)
        again = self.items(parked=t)
        self.assertEqual([k for k, _ in first], ["expired"])
        self.assertEqual(first, again, "the same text each round, so the unchanged check can compare it")

    def test_a_wait_that_never_came_is_listed(self):
        got = self.items(waitFor={"conds": [{"thread": "T2", "is": "done"}], "by": "engine", "set": stamp(30), "text": "T2 is done"})
        self.assertEqual([k for k, _ in got], ["expired"])

    def test_a_closed_thread_and_a_review_thread_are_never_listed(self):
        self.assertIsNone(self.items(status="done", hold=self.hold(30)))
        self.assertIsNone(self.items(kind="review", hold=self.hold(30)))


if __name__ == "__main__":
    unittest.main()
