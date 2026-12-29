"""The Needs-you "accept (N)" counts exactly the threads its click closes.

The bulk accept (POST /api/accept-done) closes only a finished work thread that waits on nothing: never a review or
probe thread (each closes by its own accept), nor one whose own question waits for the user, one with a card open, a
run, a queued message or an instruction of the user's own still undelivered. The page counted every finished row in
"needs you", so the button said more than a click would close. The server now marks the threads it would close
(acceptable) by the same rule the click is checked by, and the page counts only those.
Run:  python -I tests/test_bulk_accept_count.py
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-bulk-accept-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, payload, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

import test_index_ui as page_ui      # the page's code, run in node

RAN, ASKED, LATER = "2026-11-30T09:00:00Z", "2026-11-30T09:30:00Z", "2026-11-30T10:00:00Z"
# each finished thread in "needs you", and whether the bulk accept closes it
CASES = {
    "T1": ("a finished work thread", {}, True),
    "T2": ("another finished work thread", {}, True),
    "T3": ("a finished probe", {"kind": "probe", "probeDone": True}, False),
    "T4": ("a finished review", {"kind": "review", "reviewOf": "T1", "reviewDone": True}, False),
    "T5": ("its own question waits for the user",
           {"needs": "Which name should the export use?", "lastDecision": {"kind": "ask-user", "at": ASKED}}, False),
    "T6": ("a permission card waits for the user", {}, False),
    "T7": ("an instruction of the user's own is still undelivered", {}, False),
}


def finished(tid, **fields):
    return {"id": tid, "title": CASES[tid][0], "status": "need", "driver": "board", "run": "idle", "complete": True,
            "needs": "", "options": [], "updated": f"shown-{tid}", **fields}


def ran(tid):
    return {"id": f"m{tid}", "thread": tid, "state": "answered", "at": RAN, "answeredAt": RAN, "text": "build it",
            "answer": "Built it.", "summary": "Built it."}


class BulkAcceptCount(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def req(self, method, path, body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={"Host": f"127.0.0.1:{config.PORT}", "Origin": f"http://127.0.0.1:{config.PORT}",
                           "Content-Type": "application/json", "Cookie": f"{web.COOKIE}={config.SESSION}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def setUp(self):
        threads = {tid: finished(tid, **fields) for tid, (_, fields, _) in CASES.items()}
        threads["ORCH"] = {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "run": "idle"}
        messages = [ran(tid) for tid in CASES]
        messages.append({"id": "mT7u", "thread": "T7", "state": "failed", "principal": "user", "at": LATER,
                         "text": "and update the changelog"})
        with store.lock:
            store.state.clear()
            store.state.update(threads=threads, messages=messages, alwaysAllowed={"tools": []},
                               orchEvents={"pending": []},
                               permissions=[{"id": "p6", "thread": "T6", "state": "waiting", "tool": "Bash",
                                             "input": {"command": "npm publish"}, "at": LATER}])

    def counted(self, page):
        """What the page's Needs-you button says, and the threads a click on it sends, from this page data."""
        return page_ui.page_run(
            f"const P={json.dumps(page)}; S.threads=P.threads; S.messages=P.messages; S.permissions=P.permissions;"
            " threads=Object.values(S.threads); const spec=primaryActionSpec('need');"
            " console.log(JSON.stringify({label:spec.label, ids:spec.targets.map(t=>t.id).sort()}));")

    def test_the_count_is_what_a_click_closes(self):
        closes = {tid for tid, (_, _, yes) in CASES.items() if yes}
        with store.lock:
            full = payload.page_state(store.state)
            live = payload.page_state(store.state, lazy=True)          # the live page's data
            tabs = {tid: t["tab"] for tid, t in full["threads"].items() if tid != "ORCH"}
        self.assertEqual(set(tabs.values()), {"need"}, tabs)            # every one of them shows in "needs you"
        for page in (full, live):
            self.assertEqual({tid for tid, t in page["threads"].items() if t.get("acceptable")}, closes)
        drawn = self.counted(live)
        self.assertEqual(drawn, {"label": f"accept ({len(closes)})", "ids": sorted(closes)})
        # an older page sends every finished row: the server closes exactly the threads it marked
        code, reply = self.req("POST", "/api/accept-done",
                               {"threads": {tid: f"shown-{tid}" for tid in CASES}})
        self.assertEqual(code, 200)
        self.assertEqual(sorted(reply["closed"]), sorted(closes))
        with store.lock:
            after = {tid: store.state["threads"][tid]["status"] for tid in CASES}
        self.assertEqual(after, {tid: "done" if tid in closes else "need" for tid in CASES})
        # and the button counts nothing more: what is left closes only by its own row
        with store.lock:
            left = payload.page_state(store.state, lazy=True)
        self.assertEqual(self.counted(left), {"label": "accept", "ids": []})

    def test_a_thread_that_changed_since_the_page_drew_it_is_left_alone(self):
        # the click carries the version each row showed: a thread updated since is not closed by it
        code, reply = self.req("POST", "/api/accept-done", {"threads": {"T1": "shown-T1", "T2": "an older version"}})
        self.assertEqual((code, reply["closed"]), (200, ["T1"]))
        with store.lock:
            self.assertEqual(store.state["threads"]["T2"]["status"], "need")

    def test_a_message_the_board_accepts_leaves_the_count_at_once(self):
        # the bulk accept never closes a thread with a message waiting: once the board takes one, the thread leaves
        # the count and loses its mark before the thread's next update arrives
        with store.lock:
            live = payload.page_state(store.state, lazy=True)
        sent = {"id": "m9", "thread": "T2", "state": "queued", "text": "and the docs", "principal": "user",
                "at": "2026-12-27T10:00:00Z"}
        got = page_ui.page_run(
            f"const P={json.dumps(live)}; S.threads=P.threads; S.messages=P.messages; S.permissions=P.permissions;"
            " threads=Object.values(S.threads); const out=[];"
            " const shown=()=>out.push([primaryActionSpec('need').label, 'acceptable' in S.threads.T2]); shown();"
            f" applySent('T2',{{message:{json.dumps(sent)},thread:{{id:'T2',status:'need',needs:''}}}}); shown();"
            " console.log(JSON.stringify(out));")
        self.assertEqual(got, [["accept (2)", True], ["accept (1)", False]])


if __name__ == "__main__":
    unittest.main()
