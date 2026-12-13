"""A thread that waits to start on a thread only the user's answer moves says so on its row: "waiting to start: T2
reports its goal reached (T2 waits for you)", and down a chain of waits "(T3 waits for T2, which waits for you)".
Run:  python -I tests\\test_waiting_chain_says_who.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-chain-who-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, startwhen, store
assert config.DATA == TMP, "tests must never touch the real data folder"


def goal(tid):
    return {"thread": tid, "is": "goal_reached"}


class ChainSaysWho(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        th = store.state["threads"]
        th["T2"] = {"id": "T2", "status": "need", "run": "idle", "needs": "Raise the packages spending limit?"}
        th["T3"] = {"id": "T3", "status": "need", "run": "idle", "needs": "", "waitFor": {"conds": [goal("T2")]}}
        th["T4"] = {"id": "T4", "status": "working", "run": "running", "needs": ""}

    def test_a_condition_on_a_thread_that_waits_for_the_user_says_so(self):
        with store.lock:
            text = startwhen.plain({"conds": [goal("T2"), goal("T3")]})
        self.assertEqual(text, "T2 reports its goal reached (T2 waits for you) and "
                               "T3 reports its goal reached (T3 waits for T2, which waits for you)")

    def test_a_working_thread_or_a_met_condition_says_nothing_more(self):
        with store.lock:
            self.assertEqual(startwhen.plain({"conds": [goal("T4")]}), "T4 reports its goal reached")
            self.assertEqual(startwhen.plain({"conds": [dict(goal("T2"), met=True)]}), "T2 reports its goal reached ✓")

    def test_a_loop_of_waits_ends(self):
        th = store.state["threads"]
        th["T5"] = {"id": "T5", "status": "need", "run": "idle", "needs": "", "waitFor": {"conds": [goal("T6")]}}
        th["T6"] = {"id": "T6", "status": "need", "run": "idle", "needs": "", "waitFor": {"conds": [goal("T5")]}}
        with store.lock:
            self.assertEqual(startwhen.stuck_on_user("T5"), "")


if __name__ == "__main__":
    unittest.main()
