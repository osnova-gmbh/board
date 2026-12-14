"""The thread the user is looking at goes with their messages to the orchestrator (board/looking.py).

The user reads a thread in the board's main window and talks to the orchestrator in a separate window. The page says
which thread is open (POST /api/looking), the live feed carries it, and a message to the orchestrator names it: the
run reads one line before the user's words, so "this" or "here" can be resolved. The words stay what the user typed.
Run:  python -I tests\\test_looking.py
"""
import atexit
import http.client
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-looking-"))
atexit.register(shutil.rmtree, TMP, True)     # also when run as "python -I tests\..." (no pytest folder to clean up)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, intake, looking, payload, runs, steer, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"
from http.server import ThreadingHTTPServer

HOST = f"127.0.0.1:{config.PORT}"
ORIGIN = f"http://127.0.0.1:{config.PORT}"
LINE = ('(The user is looking at T5 "fix the login page" on the board while writing this; "this", "here" or "it" most '
        'likely mean that thread.)')


def board_state():
    th = {tid: {"id": tid, "title": title, "driver": "board", "cwd": str(TMP), "status": "need", "run": "idle",
                "options": [], "mode": "default", "allowed": []}
          for tid, title in (("ORCH", "orchestrator"), ("T5", "fix the login page"), ("T6", "billing  export"))}
    return {"threads": th, "messages": [], "permissions": []}


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.saved = (store.state, runs.start_run, store.save_and_push, web.H._agent)
        store.state = board_state()
        self.started, self.pushes = [], []
        runs.start_run = lambda tid, msg: self.started.append((tid, msg))
        store.save_and_push = lambda: self.pushes.append(1)

    def tearDown(self):
        store.state, runs.start_run, store.save_and_push, web.H._agent = self.saved

    def req(self, path, body, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": HOST, "Origin": ORIGIN, "Content-Type": "application/json"}
        if cookie:
            h["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        c.request("POST", path, body=json.dumps(body).encode(), headers=h)
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out


class LookingRoute(Server):
    def test_sets_and_clears(self):
        st, out = self.req("/api/looking", {"thread": "T5", "via": "chat"})
        self.assertEqual(st, 200)
        self.assertEqual(out["looking"]["thread"], "T5")
        self.assertEqual(out["looking"]["title"], "fix the login page")
        self.assertEqual(store.state["looking"]["thread"], "T5")
        self.assertEqual(store.state["looking"]["via"], "chat")
        self.assertTrue(store.state["looking"]["at"])
        self.assertEqual(len(self.pushes), 1)
        st, out = self.req("/api/looking", {"thread": "T6", "via": "screen"})
        self.assertEqual((st, store.state["looking"]["thread"], len(self.pushes)), (200, "T6", 2))
        st, out = self.req("/api/looking", {"thread": ""})
        self.assertEqual((st, out["looking"]), (200, None))
        self.assertNotIn("looking", store.state)
        self.assertEqual(len(self.pushes), 3)
        self.req("/api/looking", {"thread": "T5", "via": "screen"})
        st, out = self.req("/api/looking", {"thread": None})
        self.assertEqual((st, out["looking"]), (200, None))
        self.assertNotIn("looking", store.state)

    def test_unchanged_thread_writes_and_pushes_nothing(self):
        self.req("/api/looking", {"thread": "T5", "via": "chat"})
        at = store.state["looking"]["at"]
        st, out = self.req("/api/looking", {"thread": "T5", "via": "chat"})
        self.assertEqual(st, 200)
        self.assertEqual(out["looking"]["thread"], "T5")
        self.assertEqual(len(self.pushes), 1, "the same thread, opened the same way: no save, no push")
        self.assertEqual(store.state["looking"], {"thread": "T5", "via": "chat", "at": at})

        self.req("/api/looking", {"thread": ""})
        self.req("/api/looking", {"thread": ""})
        self.assertEqual(len(self.pushes), 2, "clearing what is clear: no push")

    def test_the_same_thread_opened_another_way_updates_the_stored_via(self):
        self.req("/api/looking", {"thread": "T5", "via": "chat"})
        st, out = self.req("/api/looking", {"thread": "T5", "via": "screen"})
        self.assertEqual((st, out["looking"]["via"]), (200, "screen"))
        self.assertEqual(store.state["looking"]["via"], "screen")
        self.assertEqual(len(self.pushes), 2)

    def test_unknown_threads_and_the_orchestrator_are_refused(self):
        for body in ({"thread": "T99", "via": "chat"}, {"thread": "ORCH", "via": "chat"}, {"thread": 5},
                     {"thread": "T5", "via": "elsewhere"}, {"thread": "T5", "via": "row"}):
            st, _ = self.req("/api/looking", body)
            self.assertEqual(st, 400, body)
        self.assertNotIn("looking", store.state)
        self.assertEqual(self.pushes, [])

    def test_agents_are_refused(self):
        st, _ = self.req("/api/looking", {"thread": "T5", "via": "chat"}, cookie=False)
        self.assertEqual(st, 403)
        web.H._agent = lambda self: "T6"                 # an agent that got hold of the cookie
        st, _ = self.req("/api/looking", {"thread": "T5", "via": "chat"})
        self.assertEqual(st, 403)
        self.assertNotIn("looking", store.state)
        self.assertNotIn("/api/looking", web.AGENT_PATHS)


class SendToOrchestrator(Server):
    def test_the_users_message_names_the_thread_and_keeps_its_words(self):
        st, _ = self.req("/api/send", {"thread": "ORCH", "text": "what does this mean?", "by": "you", "looking": "T5"})
        self.assertEqual(st, 200)
        m = store.state["messages"][-1]
        self.assertEqual(m["text"], "what does this mean?")
        self.assertEqual(m["looking"], {"thread": "T5", "title": "fix the login page"})

    def test_ignored_from_agents_for_other_threads_and_for_unknown_ones(self):
        self.req("/api/send", {"thread": "ORCH", "text": "a note", "looking": "T5"}, cookie=False)
        self.assertNotIn("looking", store.state["messages"][-1])
        self.req("/api/send", {"thread": "T6", "text": "go on with it", "by": "you", "looking": "T5"})
        self.assertEqual(store.state["messages"][-1]["thread"], "T6")
        self.assertNotIn("looking", store.state["messages"][-1])
        for bad in ("T99", "ORCH", 7, ""):
            store.state["messages"].clear()
            self.req("/api/send", {"thread": "ORCH", "text": f"check {bad}", "by": "you", "looking": bad})
            self.assertNotIn("looking", store.state["messages"][-1], bad)
        web.H._agent = lambda self: "ORCH"               # an agent with the cookie counts as an agent
        self.req("/api/send", {"thread": "ORCH", "text": "from a run", "looking": "T5"})
        self.assertNotIn("looking", store.state["messages"][-1])


class PageState(unittest.TestCase):
    def test_page_state_carries_looking_with_its_title(self):
        st = board_state()
        self.assertIsNone(payload.page_state(st)["looking"])
        looking.put(st, "T6", "screen", "2026-12-13T10:00:00Z")
        self.assertEqual(payload.page_state(st)["looking"],
                         {"thread": "T6", "via": "screen", "at": "2026-12-13T10:00:00Z", "title": "billing export"})
        del st["threads"]["T6"]
        self.assertIsNone(payload.page_state(st)["looking"], "a thread that is gone: null")
        st["looking"] = "garbage"
        self.assertIsNone(payload.page_state(st)["looking"])

    def test_the_feed_sends_it_when_it_changes(self):
        f = payload.Feed()
        st = board_state()
        q = f.subscribe(st)
        self.assertIsNone(json.loads(q.get_nowait())["looking"])
        looking.put(st, "T5", "chat", "2026-12-13T10:00:00Z")
        f.publish(st)
        upd = json.loads(q.get_nowait())
        self.assertEqual(upd["looking"]["thread"], "T5")
        self.assertEqual(upd["looking"]["title"], "fix the login page")
        self.assertNotIn("threads", upd)
        f.publish(st)
        self.assertTrue(q.empty(), "nothing changed: nothing sent")
        st["threads"]["T5"]["title"] = "fix the sign-in page"
        f.publish(st)
        self.assertEqual(json.loads(q.get_nowait())["looking"]["title"], "fix the sign-in page")
        looking.put(st, "", "", "")
        f.publish(st)
        self.assertIsNone(json.loads(q.get_nowait())["looking"])
        f.resync(q)
        self.assertIn("looking", json.loads(q.get_nowait()))
        f.unsubscribe(q)


class RunText(unittest.TestCase):
    def setUp(self):
        self.saved = store.state
        store.state = board_state()

    def tearDown(self):
        store.state = self.saved

    def msg(self, mid, text, lk=True, **kw):
        m = {"id": mid, "thread": "ORCH", "text": text, "at": "2026-12-13T10:00:00Z", "state": "queued", **kw}
        if lk:
            m["looking"] = {"thread": "T5", "title": "fix the login page"}
        store.state["messages"].append(m)
        return m

    def test_context_line(self):
        self.assertEqual(looking.context_line({"looking": {"thread": "T5", "title": "fix the login page"}}), LINE)
        self.assertEqual(looking.context_line({"text": "x"}), "")
        self.assertEqual(looking.context_line({"looking": "T5"}), "")

    def test_a_single_message_starts_with_the_context_line(self):
        m = self.msg("a", "what does this mean?")
        with store.lock:
            text = runs.opening("ORCH", m)
        self.assertTrue(text.startswith(LINE + "\n\n"), text)
        self.assertRegex(text, r"what does this mean\?\n\n\(message [a-z2-7]{8}\)$")     # and the id of the message, to read
        self.assertEqual(m["text"], "what does this mean?")
        plain = self.msg("b", "hello", lk=False)
        self.assertEqual(intake.run_text(plain), "hello")

    def test_merged_messages_each_carry_their_own(self):
        lead = self.msg("a", "do that here")
        self.msg("b", "and the tests", lk=False)
        with store.lock:
            intake.merge_queued(lead)
            text = intake.run_text(lead)
        first, second = text.split("[2]")
        self.assertIn(LINE + "\n\ndo that here", first)
        self.assertNotIn("looking at", second)
        self.assertIn("and the tests", second)
        self.assertNotIn("looking at", intake.run_text(lead, context=False))

    def test_a_message_steered_into_a_live_turn_starts_with_it(self):
        d = TMP / "steer"
        d.mkdir(exist_ok=True)
        m = self.msg("s1", "what is this?")
        steer.steer_into({"steerDir": str(d), "cwd": str(TMP)}, m)
        handed = json.loads((d / "s1.json").read_text(encoding="utf-8"))["text"]
        self.assertTrue(handed.startswith(LINE + "\n\n"), handed)
        self.assertIn("what is this?", handed)


if __name__ == "__main__":
    unittest.main()
