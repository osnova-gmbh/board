"""A thread whose open question is the user's is not re-run, re-decided or nudged until the user writes or clicks
(14 Dec, T420: $10.50 re-asking one question; the decider bounced every 1-2 minutes). One test per wake path: the
decision engine, the board's continues and nudges, the round's check-in, the wait wake-up, the restart's re-decide.
Threads that ask nobody decide as before.
Run:  python -I tests/test_user_question_stays.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-askstay-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import app, config, decider, decisions, rounds, runs, status, store, threads, waits
assert config.DATA == TMP


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


ANSWER = "Done.\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none"


def put(tid="T9", asking=True, decided_ago=60, **kw):
    """A thread whose run answered 120 s ago; asking: its decision (decided_ago s ago) asked the user."""
    t = {"id": tid, "title": tid, "goal": "g", "cwd": str(TMP), "driver": "board", "status": "need", "run": "idle",
         "needs": "May I merge the PR?" if asking else "", "options": [], "updated": stamp(30), **kw}
    if asking:
        t["lastDecision"] = {"kind": "ask-user", "words": "asks you", "short": "q", "reason": "r", "at": stamp(decided_ago)}
    else:
        t["lastDecision"] = {"kind": "continue", "words": "continues", "short": "c", "reason": "r", "at": stamp(decided_ago)}
    m = {"id": "m1", "thread": tid, "text": "go", "at": stamp(200), "answeredAt": stamp(120), "state": "answered", "answer": ANSWER}
    store.state["threads"] = {tid: t}
    store.state["messages"] = [m]
    store.state["permissions"] = []
    store.procs.clear()
    return t, m


class UserQuestionStays(unittest.TestCase):
    def setUp(self):
        self.engine_calls, self.sent = [], []
        self._ask, self._enq, self._save = decider.ask_engine, runs.start_run, store.save_and_push
        decider.ask_engine = lambda *a, **k: self.engine_calls.append(a) or ({}, {}, "engine out", 1)
        runs.start_run = lambda tid, m: self.sent.append((tid, m["text"]))
        store.save_and_push = lambda *a, **k: None

    def tearDown(self):
        decider.ask_engine, runs.start_run, store.save_and_push = self._ask, self._enq, self._save

    # --- the predicate
    def test_predicate(self):
        t, m = put()
        self.assertTrue(status.asks_user("T9", t))
        m["state"] = "queued"                              # the user wrote: something is queued
        self.assertFalse(status.asks_user("T9", t))
        m["state"], m["answeredAt"] = "answered", stamp(5)  # a newer answer than the question: it is to be decided
        self.assertFalse(status.asks_user("T9", t))
        t, _m = put(asking=False)
        self.assertFalse(status.asks_user("T9", t))

    # --- the decision engine
    def test_decide_next_skips(self):
        t, m = put()
        self.assertEqual(decisions.decide_next("T9", m, {}), "asked")
        self.assertEqual(self.engine_calls, [])
        self.assertEqual(t["needs"], "May I merge the PR?")

    def test_decide_next_still_decides_others(self):
        _t, m = put(asking=False)
        decisions.decide_next("T9", m, {})
        self.assertTrue(self.engine_calls)                 # the engine was asked, as before

    def test_redecide_waiting_skips(self):                 # policy change, stale "deciding", restart, the user's button
        put()
        self.assertEqual(decisions.waiting_threads(), [])
        self.assertEqual(decisions.redecide_waiting("policy changed"), [])
        put(asking=False)
        self.assertEqual([x for x, _ in decisions.waiting_threads()], ["T9"])

    # --- continue / check-in: the board's own messages
    def test_board_messages_dropped(self):
        put()
        for flags in ({"auto": True, "resumed": True}, {"auto": True, "orch_kind": "wait-nudge"}, {"autoRetry": 1},
                      {"wake": True, "by_orch": True, "orch_kind": "continue"}):
            self.assertIsNone(threads.enqueue("T9", "Continue.", **flags))
        self.assertEqual(self.sent, [])
        self.assertEqual(len(store.state["messages"]), 1)

    def test_users_message_goes_through(self):
        put()
        self.assertIsNotNone(threads.enqueue("T9", "Yes, merge it."))
        self.assertEqual(self.sent, [("T9", "Yes, merge it.")])

    def test_board_messages_for_others_go_through(self):
        put(asking=False)
        self.assertIsNotNone(threads.enqueue("T9", "Continue.", auto=True))
        self.assertEqual(len(self.sent), 1)

    # --- review rounds
    def test_round_leaves_it_out(self):
        t, _m = put()
        with store.lock:
            self.assertIsNone(rounds.thread_items("T9", t, time.time()))
        t, _m = put(asking=False, needs="something open")
        with store.lock:
            self.assertEqual([k for k, _ in rounds.thread_items("T9", t, time.time())], ["needs"])

    # --- wait wake-ups
    def test_wait_wakes_skip(self):
        t, _m = put(waitFor={"conds": [{"met": True}], "then": "Go on.", "text": "x"})
        woke = waits.due()
        self.assertEqual(woke, [])
        self.assertIn("waitFor", t)
        self.assertEqual(self.sent, [])

    # --- restart
    def test_restart_does_not_rerun(self):
        t, m = put(redecideAtStart=True)
        m["reviewThread"] = True
        t["needs"] = "May I merge the PR?"
        calls = []
        _d = decisions.decide_next
        decisions.decide_next = lambda *a: calls.append(a)
        try:
            app.redecide_cut_off()
        finally:
            decisions.decide_next = _d
        self.assertEqual(calls, [])
        self.assertEqual(self.engine_calls, [])
        self.assertEqual(t["needs"], "May I merge the PR?")    # the question is still shown
        self.assertEqual(t["status"], "need")

    def test_restart_continue_skips(self):
        t, _m = put()
        t["cutOff"] = "m1"
        self.assertEqual(app.continue_cut_off(), [])  # an answered message is no interrupted run
        self.assertNotIn("cutOff", t)
        self.assertEqual(self.sent, [])
        self.assertTrue(status.asks_user("T9", t))


if __name__ == "__main__":
    unittest.main()
