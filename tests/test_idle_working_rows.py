"""A row that says "working" with nothing running in it (13 Dec: four threads, each waiting for its review in another
thread, showed "working" with no run, and the review round never looks at a working thread).
- The row says where the work is: "in review by T<n>" while its review thread is open.
- The review round lists a "working" thread with nothing going in it (no run, decision, summary, probe, wait or open
  review) for 30 minutes or more; a thread waiting for its open review, or running, is left alone.
- The page, drawn from a state copy in a headless browser (tests/page_replay.py), shows the review line on the row.
Run:  python -I tests\\test_idle_working_rows.py
"""
import os
import pathlib
import re
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-idle-working-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, rounds, store
import page_replay
assert config.DATA == TMP, "tests must never touch the real data folder"
PAGE = (HERE / "static" / "board.js").read_text(encoding="utf-8")


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def state(review_open=True, ago=3600):
    return {"threads": {
        "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"},
        "T1": {"id": "T1", "title": "parser fix", "status": "working", "run": "idle", "updated": stamp(ago),
               "complete": True, "needs": "", "options": [], "waitingReview": "T2", "cwd": str(TMP)},
        "T2": {"id": "T2", "title": "quality review of T1", "status": "done" if not review_open else "working",
               "run": "running" if review_open else "idle", "kind": "review", "reviewOf": "T1", "updated": stamp(ago),
               "reviewDone": not review_open, "cwd": str(TMP)}},
        "messages": [{"id": "m1", "thread": "T1", "text": "fix it", "state": "answered", "at": stamp(ago + 60),
                      "answeredAt": stamp(ago), "answer": "Fixed.\nDONE: fixed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"}],
        "permissions": []}


class Round(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.procs.clear()

    def items(self, st, now=None):
        store.state.update(st)
        return rounds.thread_items("T1", store.state["threads"]["T1"], now or time.time())

    def test_waiting_for_an_open_review_is_left_alone(self):
        self.assertIsNone(self.items(state(review_open=True)))

    def hung(self, ago=3600):
        """The review thread is open and gave no verdict, but nothing runs in it (its run never started, or ended
        with the board)."""
        st = state(review_open=True, ago=ago)
        st["threads"]["T2"].update(run="idle", status="need")
        return st

    def test_a_hung_review_does_not_hide_its_thread(self):
        got = self.items(self.hung())
        self.assertEqual([k for k, _ in got], ["idle-working"])
        self.assertIn("waits for its review in T2", got[0][1])
        self.assertIn("no verdict", got[0][1])
        self.assertEqual(store.state["threads"]["T1"].get("waitingReview"), "T2")   # the mark stays: T2 may still answer

    def test_a_review_that_waits_to_run_still_holds_it(self):
        st = self.hung()
        st["messages"].append({"id": "r1", "thread": "T2", "text": "review", "state": "queued", "at": stamp(4000)})
        self.assertIsNone(self.items(st))

    def test_a_review_on_a_usage_limit_still_holds_it(self):
        st = self.hung()
        st["threads"]["T2"]["limit"] = {"until": stamp(-600)}
        self.assertIsNone(self.items(st))

    def test_a_review_that_just_changed_still_holds_it(self):
        st = self.hung()
        st["threads"]["T2"]["updated"] = stamp(300)
        self.assertIsNone(self.items(st))

    def test_working_with_nothing_going_is_listed(self):
        got = self.items(state(review_open=False))
        self.assertEqual([k for k, _ in got], ["idle-working"])
        self.assertIn("nothing has run in it", got[0][1])

    def test_not_listed_before_half_an_hour(self):
        self.assertIsNone(self.items(state(review_open=False, ago=600)))

    def test_a_running_or_queued_thread_is_left_alone(self):
        st = state(review_open=False)
        st["threads"]["T1"]["run"] = "running"
        self.assertIsNone(self.items(st))
        st = state(review_open=False)
        st["messages"].append({"id": "m2", "thread": "T1", "text": "go on", "state": "queued", "at": stamp(5)})
        self.assertIsNone(self.items(st))

    def test_listed_in_the_round(self):
        store.state.update(state(review_open=False))
        found = [x for x in rounds.attention() if x["thread"] == "T1"]
        self.assertEqual(found[0]["kinds"], ["idle-working"])


class RowLine(unittest.TestCase):
    def test_the_row_carries_the_review_line(self):
        self.assertIn("${movedLine(t)}${reviewLine(t)}", PAGE)
        self.assertRegex(PAGE, r"const reviewLine=t=>\{[^\n]*waitingReview")

    @unittest.skipUnless(page_replay.BROWSER, "no Chrome or Edge on this machine")
    def test_the_page_shows_in_review_by(self):
        st = state(review_open=True)
        got = page_replay.run(st, filt="waiting")
        if not got:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        self.assertIn("T1", got["tabs"]["waiting"])
        self.assertNotIn("T1", got["tabs"]["working"])
        self.assertRegex(got["rows"]["T1"]["line"], re.compile(r"in review by T2", re.I))

    @unittest.skipUnless(page_replay.BROWSER, "no Chrome or Edge on this machine")
    def test_no_review_line_when_the_review_is_closed(self):
        got = page_replay.run(state(review_open=False), filt="all")
        if not got:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        self.assertNotIn("in review by", got["rows"]["T1"]["line"])


if __name__ == "__main__":
    unittest.main()
