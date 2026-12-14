"""Every message the user sends is recorded as a click on a button or typed words ("via"), so the share of typed
answers (the sign that a card was not clear) is a standing number in the stats, not a reading of the text.
Run:  python -m pytest tests/test_message_via.py -q -p no:cacheprovider
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-via-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, runs, stats, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"


class Recorded(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.saved = runs.start_run
        runs.start_run = lambda tid, m: None
        with store.lock:
            store.state["threads"]["T1"] = {"id": "T1", "title": "t", "driver": "board", "status": "need", "run": "idle",
                                            "options": []}
            store.state["messages"] = []

    def tearDown(self):
        runs.start_run = self.saved

    def send(self, text, **extra):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/api/send", body=json.dumps({"thread": "T1", "text": text, "by": "you", **extra}),
                  headers={"Host": f"127.0.0.1:{config.PORT}", "Origin": f"http://127.0.0.1:{config.PORT}",
                           "Content-Type": "application/json", "Cookie": f"{web.COOKIE}={config.SESSION}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def last(self):
        return [m for m in store.state["messages"] if m["thread"] == "T1"][-1]

    def test_a_click_is_recorded(self):
        self.assertEqual(self.send("Merge PR 413", via="click")[0], 200)
        self.assertEqual(self.last().get("via"), "click")

    def test_typed_words_are_recorded(self):
        self.assertEqual(self.send("fix it", via="typed")[0], 200)
        self.assertEqual(self.last().get("via"), "typed")

    def test_anything_else_is_not_recorded(self):
        self.assertEqual(self.send("hello", via="telepathy")[0], 200)
        self.assertNotIn("via", self.last())
        self.assertEqual(self.send("hello again")[0], 200)
        self.assertNotIn("via", self.last())


class Standing(unittest.TestCase):
    def test_the_stats_count_clicks_and_typed_answers(self):
        now = time.time()
        stamp = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago))
        msgs = [{"id": f"m{i}", "thread": "T1", "text": "x", "at": stamp(3600 + i), "via": v}
                for i, v in enumerate(["click", "click", "typed", "typed", "typed"])]
        msgs.append({"id": "old", "thread": "T1", "text": "x", "at": stamp(3600)})        # before the field: not counted
        data = stats.gather({"threads": {"T1": {}}, "messages": msgs}, runs={}, decisions=[])
        w = stats.window(data, now - 86400, now, {})
        self.assertEqual((w["answersClicked"], w["answersTyped"], w["typedShare"]), (2, 3, 0.6))

    def test_no_answers_no_share(self):
        data = stats.gather({"threads": {}, "messages": []}, runs={}, decisions=[])
        self.assertIsNone(stats.window(data, 0, 86400, {})["typedShare"])


class ThePage(unittest.TestCase):
    JS = (HERE / "static" / "board.js").read_text(encoding="utf-8")

    def test_every_send_of_the_page_says_how(self):
        # the page's sends: its outbox's callers (outSend), the cards' and rows' bodies for /api/send
        sends = [ln for ln in self.JS.splitlines() if ("by:" in ln and "make a thread" not in ln and "function outSend" not in ln
                                                       and ('"/api/send"' in ln or "outSend(" in ln))]
        self.assertGreaterEqual(len(sends), 4)
        for ln in sends:
            self.assertRegex(ln, r'via:"(click|typed)"', ln.strip()[:120])


if __name__ == "__main__":
    unittest.main()
