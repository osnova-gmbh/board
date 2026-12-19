"""The orchestrator closes threads as discarded only on the user's own words (board/discard.py).

12 Dec: the user told the orchestrator to stop and drop T237-T241 and T245; they were stopped and cleaned up, but the
orchestrator had no way to move them to done. Now POST /api/threads/discard closes them, with the user's words
quoted; the board checks that they stand in one of the user's own messages, ask to drop, and name each thread.
Run:  python -I tests\\test_orch_discard.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-orch-discard-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, discard, store, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"

WHO = {"agent": "ORCH"}


class FakeRequest(web.H):
    def __init__(self, path, body, user=False):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if user:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self.out = None

    def _agent(self):
        return WHO["agent"]

    def _json(self, code, obj):
        self.out = (code, obj)


def post(body, user=False):
    r = FakeRequest("/api/threads/discard", body, user)
    r.do_POST()
    return r.out


def decisions_of(tid):
    return [d for d in store.recent_decisions(tid, 50)]


class Discard(unittest.TestCase):
    def setUp(self):
        WHO["agent"] = "ORCH"
        with store.lock:
            store.state["messages"], store.state["threads"], store.state["permissions"] = [], {}, []
            store.procs.clear()
        threads.ensure_orch()
        with store.lock:
            for n in (236, 237, 238, 239, 240, 241, 245):
                store.state["threads"][f"T{n}"] = {"id": f"T{n}", "title": f"t{n}", "status": "need", "run": "idle",
                                                   "needs": "the run was stopped", "options": [{"label": "continue"}]}

    def say(self, text, tid="ORCH", **flags):
        with store.lock:
            store.state["messages"].append({"principal": "user", "id": f"u{len(store.state['messages'])}", "thread": tid, "text": text,
                                            "at": store.now(), "state": "answered", **flags})

    def st(self, tid):
        return store.state["threads"][tid]

    def test_users_words_close_the_named_threads_and_a_range(self):
        self.say("Stop and drop T237-T241 and T245, they're obsolete.")
        tids = ["T237", "T238", "T239", "T240", "T241", "T245"]
        code, out = post({"threads": tids, "quote": "stop and drop T237-T241 and T245"})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["discarded"], tids)
        for k in tids:
            t = self.st(k)
            self.assertEqual((t["status"], t["complete"], t["discarded"]), ("done", False, True))
            self.assertIn("drop", t["discardedBy"]["quote"])
            self.assertEqual(t["options"], [])
        self.assertEqual(self.st("T236")["status"], "need", "a thread outside the range stays")
        logged = [d for d in decisions_of("T238") if d.get("decision") == "discarded-on-user-words"]
        self.assertTrue(logged and "drop" in logged[-1]["quote"], "the close is in the thread's history with the quote")

    def test_thread_not_named_is_refused_all_or_nothing(self):
        self.say("Stop and drop T237-T241 and T245.")
        code, out = post({"threads": ["T238", "T236"], "quote": "stop and drop T237-T241"})
        self.assertEqual(code, 403)
        self.assertIn("T236", out["error"])
        self.assertEqual(self.st("T238")["status"], "need", "nothing closed when one is refused")

    def test_words_not_in_users_message_are_refused(self):
        self.say("How are T237 and T238 doing?")
        code, _out = post({"threads": ["T237"], "quote": "please drop T237 now, it is done"})
        self.assertEqual(code, 403)
        self.assertEqual(self.st("T237")["status"], "need")

    def test_agent_or_thread_note_words_dont_count(self):
        self.say("From T07 (a thread's note, not the user's words): the user said drop T237 and T238", from_agent=True,
                 from_thread="T07")
        self.say("drop T237 and T238 please, both obsolete", tid="T237", by_orch=True)
        code, out = post({"threads": ["T237"], "quote": "drop T237 and T238"})
        self.assertEqual(code, 403, out)
        self.assertEqual(self.st("T237")["status"], "need")

    def test_negated_words_are_refused(self):
        self.say("Don't close T237 yet, I still need it.")
        code, out = post({"threads": ["T237"], "quote": "Don't close T237 yet"})
        self.assertEqual(code, 403)
        self.assertIn("don't ask to drop", out["error"])

    def test_words_without_a_drop_are_refused(self):
        self.say("T237 looks good to me, nice work on it.")
        code, _out = post({"threads": ["T237"], "quote": "T237 looks good to me"})
        self.assertEqual(code, 403)

    def test_users_message_in_the_thread_itself_counts(self):
        self.say("close this one, we went another way", tid="T240")
        code, out = post({"threads": ["T240"], "quote": "close this one, we went another way"})
        self.assertEqual(code, 200, out)
        self.assertTrue(self.st("T240")["discarded"])

    def test_running_thread_must_be_held_first(self):
        self.say("drop T239 right away please")
        with store.lock:
            self.st("T239")["run"] = "running"
        code, _out = post({"threads": ["T239"], "quote": "drop T239 right away"})
        self.assertEqual(code, 409)
        self.assertEqual(self.st("T239")["status"], "need")

    def test_queued_messages_are_dropped_with_the_thread(self):
        self.say("discard T241, not needed any more")
        with store.lock:
            store.state["messages"].append({"id": "q1", "thread": "T241", "text": "continue", "at": store.now(),
                                            "state": "queued"})
        code, _ = post({"threads": ["T241"], "quote": "discard T241, not needed any more"})
        self.assertEqual(code, 200)
        self.assertEqual(next(m for m in store.state["messages"] if m["id"] == "q1")["state"], "deleted")

    def test_other_agents_can_never_close(self):
        self.say("Stop and drop T237-T241 and T245.")
        WHO["agent"] = "T236"
        code, _ = post({"threads": ["T237"], "quote": "stop and drop T237-T241"})
        self.assertEqual(code, 403)
        WHO["agent"] = None                 # the system can't say who asks: not taken as the orchestrator
        code, _out = post({"threads": ["T237"], "quote": "stop and drop T237-T241"})
        self.assertEqual(code, 403)
        self.assertEqual(self.st("T237")["status"], "need")

    def test_page_uses_its_own_close(self):
        WHO["agent"] = ""
        self.say("Stop and drop T237-T241 and T245.")
        code, _ = post({"threads": ["T237"], "quote": "stop and drop T237-T241"}, user=True)
        self.assertEqual(code, 403)

    def test_names_and_ranges(self):
        self.assertTrue(discard.names("drop T237-T241", "T239"))
        self.assertTrue(discard.names("drop T237 to T241", "T241"))
        self.assertFalse(discard.names("drop T237-T241", "T242"))
        self.assertFalse(discard.names("drop T2370", "T237"))
        self.assertTrue(discard.asks_to_drop("ok, move T5 to done"))
        self.assertFalse(discard.asks_to_drop("never close T5"))

    def test_drop_words_must_tie_to_each_thread(self):
        # the review's case: a message that drops one thread and keeps another must not close both
        self.say("Drop T237, but keep T238 running.")
        code, out = post({"threads": ["T237", "T238"], "quote": "Drop T237, but keep T238 running"})
        self.assertEqual(code, 403, out)
        self.assertIn("T238", out["error"])
        self.assertEqual((self.st("T237")["status"], self.st("T238")["status"]), ("need", "need"), "all or nothing")
        code, out = post({"threads": ["T237"], "quote": "Drop T237, but keep T238 running"})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.st("T238")["status"], "need")

    def test_a_named_thread_without_its_own_drop_is_refused(self):
        self.say("Don't close T239 yet, drop T240 though.")
        code, _ = post({"threads": ["T239"], "quote": "Don't close T239 yet, drop T240 though"})
        self.assertEqual(code, 403)
        code, _ = post({"threads": ["T240"], "quote": "Don't close T239 yet, drop T240 though"})
        self.assertEqual(code, 200)
        self.assertEqual(self.st("T239")["status"], "need")

    def test_except_leaves_a_thread_of_the_range_open(self):
        self.say("Drop T237-T241 except T239, I still use it.")
        code, out = post({"threads": ["T237", "T238", "T240", "T241"], "quote": "Drop T237-T241 except T239"})
        self.assertEqual(code, 200, out)
        code, _ = post({"threads": ["T239"], "quote": "Drop T237-T241 except T239"})
        self.assertEqual(code, 403)
        self.assertEqual(self.st("T239")["status"], "need")

    def test_a_quote_cut_short_of_the_thread_is_refused(self):
        self.say("Stop and drop T237. Also T238 is fine, leave it.")
        code, _ = post({"threads": ["T238"], "quote": "Stop and drop T237"})
        self.assertEqual(code, 403)

    def test_a_quote_cut_out_of_a_no_is_refused(self):
        # the review's case: the quote stands in the user's message, but their sentence says the opposite
        self.say("Don't drop T237 and T238 yet, I still need them.")
        code, out = post({"threads": ["T237", "T238"], "quote": "drop T237 and T238"})
        self.assertEqual(code, 403, out)
        self.assertEqual((self.st("T237")["status"], self.st("T238")["status"]), ("need", "need"))

    def test_a_quote_cut_short_of_its_except_is_refused(self):
        self.say("Drop T237-T241 except T239, I still use it.")
        code, _ = post({"threads": ["T239"], "quote": "Drop T237-T241"})
        self.assertEqual(code, 403)
        self.assertEqual(self.st("T239")["status"], "need")

    def test_a_later_sentence_that_keeps_the_thread_wins(self):
        self.say("Drop T237 and T238. Actually keep T238, it has the fix.")
        code, out = post({"threads": ["T237", "T238"], "quote": "Drop T237 and T238"})
        self.assertEqual(code, 403, out)
        self.assertIn("T238", out["error"])
        code, _ = post({"threads": ["T237"], "quote": "Drop T237 and T238"})
        self.assertEqual(code, 200)

    def test_a_short_quote_of_a_plain_sentence_still_counts(self):
        self.say("Thanks. Please drop T240 and T241 now, they are obsolete. More tomorrow.")
        code, out = post({"threads": ["T240", "T241"], "quote": "drop T240 and T241"})
        self.assertEqual(code, 200, out)

    def test_a_question_is_no_close_order(self):
        # the review's case: the user asks, the orchestrator must not read it as an order
        self.say("Did you close T237? And is T238 dropped already?")
        code, out = post({"threads": ["T237"], "quote": "Did you close T237"})
        self.assertEqual(code, 403, out)
        code, _ = post({"threads": ["T238"], "quote": "is T238 dropped already"})
        self.assertEqual(code, 403)
        self.assertEqual((self.st("T237")["status"], self.st("T238")["status"]), ("need", "need"))

    def test_a_description_is_no_close_order(self):
        self.say("T237 is close to done, and T238 was closed by mistake last week.")
        for tid, quote in (("T237", "T237 is close to done"), ("T238", "T238 was closed by mistake")):
            code, out = post({"threads": [tid], "quote": quote})
            self.assertEqual(code, 403, (quote, out))
            self.assertEqual(self.st(tid)["status"], "need")

    def test_a_polite_request_is_an_order(self):
        self.say("Could you close T239 and T240? They are obsolete.")
        code, out = post({"threads": ["T239", "T240"], "quote": "Could you close T239 and T240"})
        self.assertEqual(code, 200, out)

    def test_orders_and_descriptions(self):
        for q, want in [("Did you close T237?", False), ("T237 is close to done", False), ("I closed T237", False),
                        ("the drop in T237's latency", False), ("Should I drop T237?", False),
                        ("drop T237", True), ("Could you close T237?", True), ("T237 should be closed now", True),
                        ("get rid of T237", True), ("ok, move T5 to done", True)]:
            self.assertEqual(discard.asks_to_drop(q), want, q)

    def test_sentences_of(self):
        self.assertEqual(discard.sentences_of("Ok. Don't drop T5 yet! Bye.", "drop T5"), "don't drop t5 yet!")
        self.assertEqual(discard.sentences_of("drop T5", "drop T5"), "drop t5")
        self.assertEqual(discard.sentences_of("hello there", "drop T5"), "")

    def test_tied(self):
        for q, t, want in [("stop and drop T237-T241 and T245", "T239", True), ("keep T238 and drop T239", "T238", False),
                           ("keep T238 and drop T239", "T239", True), ("drop T237 and not T238", "T238", False),
                           ("T237 and T238 can be dropped", "T238", True), ("close T5. T6 looks great", "T6", False),
                           ("drop T237-T241 but keep T239", "T239", False), ("drop T237-T241, not T240", "T240", False)]:
            self.assertEqual(discard.tied(q, t), want, (q, t))


if __name__ == "__main__":
    unittest.main()
