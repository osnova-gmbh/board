"""There is no "waiting" state: a thread is working, needs you, or done (the user, 5 Dec). A thread the board can't take
further (the server's "park") shows what is open in "needs you"; only a wait the board ends by itself, the usage limit,
keeps no line for the user. No engine and no agent is ever run here.
Run:  python -I tests\\test_no_waiting_state.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-no-waiting-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, events, limits, status, store
assert config.DATA == TMP, "tests must never touch the real data folder"


class NoWaitingState(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.msg = {"id": "m1", "thread": "T1", "text": "go", "state": "answered", "answer": "Built.\nLEFT: the CLI wiring"}
        store.state["messages"].append(self.msg)
        self.t = {"id": "T1", "title": "demo", "status": "working", "run": "idle", "options": [], "needs": ""}
        store.state["threads"]["T1"] = self.t

    def test_a_park_puts_the_thread_in_needs_you_with_what_is_open(self):
        with store.lock:
            self.assertTrue(status.park("T1", self.t, self.msg, "the CLI wiring."))
        self.assertEqual(self.t["status"], "need")
        self.assertEqual(self.t["needs"], "Not finished: the CLI wiring. Start it with a button, or move it to done if "
                                          "that is enough.")
        self.assertFalse(self.t["complete"])

    def test_a_park_without_a_note_still_says_something(self):
        with store.lock:
            status.park("T1", self.t, self.msg, "")
        self.assertTrue(self.t["needs"].startswith("Not finished: its last report still lists something open"))

    def test_the_usage_limit_asks_nothing(self):
        with store.lock:
            limits.wait_for_reset("T1", self.t, self.msg, "decision", "4:30am")
        self.assertEqual(self.t["needs"], "")
        self.assertIn("limit", self.t)                          # the page shows it as working; the board resumes it

    def test_threads_parked_before_show_what_is_open_at_start(self):
        old = {"id": "T10", "status": "need", "run": "idle", "needs": "", "parked": {"note": "Customer decisions."}}
        limit = {"id": "T11", "status": "need", "run": "idle", "needs": "", "parked": {"note": "the usage limit"},
                 "limit": {"until": "2099-01-01T00:00:00Z"}}
        asks = {"id": "T12", "status": "need", "run": "idle", "needs": "Which design?", "parked": {"note": "x"}}
        closed = {"id": "T13", "status": "done", "run": "idle", "needs": "", "parked": {"note": "x"}}
        for t in (old, limit, asks, closed):
            store.state["threads"][t["id"]] = t
        with store.lock:
            self.assertEqual(status.parked_to_needs(), ["T10"])
        self.assertEqual(old["needs"], "Not finished: Customer decisions. Start it with a button, or move it to done "
                                       "if that is enough.")
        self.assertEqual((limit["needs"], asks["needs"], closed["needs"]), ("", "Which design?", ""))

    def test_the_orchestrator_hears_a_park_soon_even_with_an_older_settings_file(self):
        real = events.event_settings
        events.event_settings = lambda: {"levels": config.DEFAULT_EVENTS["levels"], "rules": [],
                                         "defaults": {"ask-user": "soon", "pause": "soon", "complete": "digest"}}
        try:
            self.assertEqual(events.event_level("park", ""), "soon")
            self.assertEqual(events.event_level("complete", ""), "digest")
        finally:
            events.event_settings = real


if __name__ == "__main__":
    unittest.main()
