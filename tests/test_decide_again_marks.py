"""The page offers "decide again" exactly where the server decides a thread again (decisions.waiting_threads). Two of
the server's checks rest on what the page cannot see for itself, so the page data marks them: a thread whose latest
message is a finished run of its own (ownAnswerLast: not a review's verdict, not a message of yours still to go) and
one already picked to be decided again whose turn is still to come (redeciding).
Run:  python -I tests/test_decide_again_marks.py
"""
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-decide-again-marks-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, decisions, payload, store
assert config.DATA == TMP, "tests must never touch the real data folder"

AT = "2026-11-30T09:00:00Z"
ANSWER = "Built it.\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none"


def parked(tid):
    """Handed to the orchestrator and parked: it sits in "waiting", which the live page cuts down to its row."""
    return {"id": tid, "title": tid, "goal": "g", "driver": "board", "status": "need", "run": "idle", "needs": "",
            "handoff": {"at": AT, "why": "the orchestrator reviews it"},
            "parked": {"note": "waits for the supplier", "on": "outside", "at": AT}, "updated": AT}


def ran(i, tid, **kw):
    return {"id": f"m{i}", "thread": tid, "text": "carry on", "at": AT, "answeredAt": AT, "state": "answered",
            "answer": ANSWER, **kw}


def until(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.01)


class PageMarksWhatTheServerDecidesAgain(unittest.TestCase):
    def setUp(self):
        self._save, self._decide = store.save_and_push, decisions.decide_next
        store.save_and_push = lambda: None
        store.procs.clear()
        decisions._again.clear()
        store.state["permissions"] = []

    def tearDown(self):
        store.save_and_push, decisions.decide_next = self._save, self._decide
        decisions._again.clear()

    def seen(self, **kw):
        """The page data's threads, and the threads the server would decide again now."""
        with store.lock:
            return payload.page_state(store.state, **kw)["threads"], {tid for tid, _ in decisions.waiting_threads()}

    def test_the_latest_message_decides_it_as_on_the_server(self):
        store.state["threads"] = {tid: parked(tid) for tid in ("T1", "T2", "T3", "T4", "T5", "T6")}
        store.state["messages"] = [
            ran(1, "T1"),                                                           # its own finished run
            ran(2, "T2"), ran(3, "T2", text="quality review", review="quality", reviewThread="T9",
                              answer="quality: nothing to fix."),                   # its review's verdict last
            ran(4, "T3"), {"id": "m5", "thread": "T3", "text": "and the docs", "at": AT, "state": "held"},  # yours, held
            ran(6, "T4", state="stopped"),                                          # a run that broke off
            ran(7, "T5", answer=""),                                                # answered with nothing
            ran(8, "T6"), {"id": "m9", "thread": "T6", "text": "x", "at": AT, "state": "deleted"},  # deleted after it
        ]
        for lazy in (False, True):       # the live page cuts its waiting rows down: the marks stay on them
            threads, taken = self.seen(lazy=lazy)
            self.assertEqual(taken, {"T1", "T6"})
            self.assertEqual({tid for tid, t in threads.items() if t.get("ownAnswerLast")}, taken, lazy)
            self.assertFalse(any(t.get("redeciding") for t in threads.values()), lazy)
            if lazy:
                self.assertTrue(threads["T1"].get("lazyStub") and threads["T2"].get("lazyStub"))

    def test_a_thread_picked_to_be_decided_again_is_marked_until_its_turn_ends(self):
        # "decide again" on two threads decides them one after the other. While the first is decided, the second
        # waits its turn: the page data marks it, and the server refuses to pick it a second time
        store.state["threads"] = {"T1": parked("T1"), "T2": parked("T2")}
        store.state["messages"] = [ran(1, "T1"), ran(2, "T2")]
        started, release = [], threading.Event()

        def decide(tid, last, summary, **kw):     # the engine's call, held until the test lets it go
            started.append(tid)
            release.wait(10)

        decisions.decide_next = decide
        try:
            self.assertEqual(decisions.redecide_waiting("decide again", only=["T1", "T2"]), ["T1", "T2"])
            until(lambda: started == ["T1"])
            threads, taken = self.seen()
            self.assertTrue(threads["T1"].get("deciding"))
            self.assertTrue(threads["T2"].get("redeciding"))
            self.assertFalse(threads["T2"].get("deciding"))
            self.assertEqual(taken, set())
            self.assertEqual(decisions.redecide_waiting("decide again", only=["T2"]), [])    # refused meanwhile
            stubs, _ = self.seen(lazy=True)
            self.assertTrue(stubs["T2"].get("lazyStub") and stubs["T2"].get("redeciding"))
        finally:
            release.set()
        until(lambda: started == ["T1", "T2"] and not decisions._again
              and not any(t.get("deciding") for t in store.state["threads"].values()))
        threads, taken = self.seen()
        self.assertFalse(any(t.get("redeciding") for t in threads.values()))
