"""The user's own words "close this", "accept as done" or the like (English or German) close the thread, exactly as the
click on "accept as done" does (the architecture review's L4: on 13 Dec a user's "close this thread as done" in words
changed nothing, and the engine and the review gate went on deciding on the thread for hours).
Run:  python -I tests\\test_close_in_words.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-close-words-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store, textrules, web
assert config.DATA == TMP, "tests must never touch the real data folder"

YES = ["close this", "Close this thread", "close it", "close the thread.", "accept as done", "Please accept as done",
       "accept it as done", "mark it done", "mark this as done", "move it to done", "close this thread as done", "close T12",
       "confirm it's done", "ok, close this", "Schließ das", "schließe diesen Thread bitte", "bitte schließen",
       "als erledigt markieren", "Akzeptiere es als erledigt", "Das kannst du schließen", "nach done verschieben",
       "markiere das als erledigt", "Thread bitte abschließen"]
NO = ["don't close this", "do not accept as done", "close this after the deploy", "accept as done, then deploy",
      "close this and push it", "close the PR", "Please close the pull request and merge", "what does close mean?",
      "can you close the window", "close it once CI is green", "when the tests pass, close this", "nicht schließen",
      "Schließe das nicht", "schließ das nach dem Deploy", "schließ das Fenster", "bitte schließen und dann deployen",
      "", "continue", "the work is done, now merge it", "close this\nand then write the notes"]


class Words(unittest.TestCase):
    def test_close_requests(self):
        for x in YES:
            with self.subTest(x):
                self.assertTrue(textrules.close_request(x), x)

    def test_everything_else_is_a_message(self):
        for x in NO:
            with self.subTest(x):
                self.assertFalse(textrules.close_request(x), x)


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def _opts(path, body, cookie=True, agent=""):
    return locals()          # the old FakeRequest signature, kept so every call site reads the same


def post(path, body, *_a, **_kw):
    o = _opts(path, body, *_a, **_kw)
    cookie = o.get("cookie", o.get("signed", o.get("user", o.get("token", True))))
    agent = o.get("agent", "")
    body = body
    return _post(path, body, cookie=bool(cookie), agent=agent)


class Closing(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done", "driver": "board", "cwd": str(TMP)},
                                        "T01": {"id": "T01", "title": "work", "status": "need", "driver": "board", "cwd": str(TMP),
                                                "complete": True, "needs": "", "options": [{"label": "x", "text": "y"}],
                                                "grants": {}, "parked": {"note": "n"}, "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ")}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.started = []
        self.addCleanup(setattr, runs, "start_run", runs.start_run)
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        runs.start_run = lambda tid, msg: self.started.append(msg)
        store.save_and_push = lambda *a, **k: None

    def messages(self):
        return [m for m in store.state["messages"] if m["thread"] == "T01"]

    def test_accept_done_requires_page_and_rechecks_selected_versions(self):
        rows = store.state["threads"]
        body = {"threads": {"T01": rows["T01"]["updated"]}}
        for tid, changes in (("T02", {"run": "running"}), ("T03", {"complete": False}),
                             ("T04", {"waitingReview": "T09"}), ("T05", {}), ("T06", {}), ("T07", {})):
            rows[tid] = dict(rows["T01"], id=tid, **changes)
            body["threads"][tid] = rows[tid]["updated"]
        rows["T09"] = {"kind": "review", "status": "working", "run": "running"}
        rows["T05"]["updated"] = "newer"
        store.state["messages"].append({"thread": "T06", "state": "queued"})
        store.state["permissions"].append({"thread": "T07", "state": "waiting"})
        self.assertEqual(post("/api/accept-done", body, cookie=False, agent="ORCH")[0], 403)
        self.assertEqual(post("/api/accept-done", body), (200, {"ok": True, "closed": ["T01"]}))
        self.assertEqual(post("/api/accept-done", body)[1]["closed"], [])
        self.assertEqual(rows["T01"]["status"], "done")
        self.assertTrue(all(rows[tid]["status"] == "need" for tid in body["threads"] if tid != "T01"))

    def test_the_words_close_the_thread_as_the_click_does(self):
        click = json.loads(json.dumps(store.state["threads"]["T01"]))

        def close(path, body):
            store.state["threads"]["T01"] = json.loads(json.dumps(click))
            before_precise = time.time()
            before = store.now()
            code, out = post(path, body)
            after = store.now()
            after_precise = time.time()
            self.assertEqual((code, out), (200, {"ok": True}))
            t = dict(store.state["threads"]["T01"])
            # Each request sets its own close and decision cutoff times, possibly in different seconds.
            updated, cutoff = t.pop("updated"), t.pop("decisionsFrom")
            self.assertLessEqual(before, updated)
            self.assertLessEqual(updated, cutoff)
            self.assertLessEqual(cutoff, after)
            closed = t.pop("closedAt")
            self.assertLessEqual(before_precise, closed)
            self.assertLessEqual(closed, after_precise)
            self.assertEqual(t.pop("acceptedAt"), closed)
            self.assertEqual(t["outcome"], "closed")
            return t

        by_click = close("/api/status", {"thread": "T01", "status": "done", "by": "you"})
        for words in ("close this", "accept as done", "Schließ das"):
            with self.subTest(words):
                t = close("/api/send", {"thread": "T01", "text": words})
                self.assertEqual((t["status"], t["complete"]), ("done", False))
                self.assertNotIn("parked", t)
                self.assertEqual(t, by_click)
                self.assertEqual(self.messages(), [])                         # nothing is sent to the agent
                self.assertEqual(self.started, [])
        d = [json.loads(x) for x in (config.DATA / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(d[-1]["decision"], "close-in-words")

    def test_other_words_are_a_message_and_do_not_close(self):
        code, _ = post("/api/send", {"thread": "T01", "text": "close this after the deploy"})
        self.assertEqual(code, 200)
        self.assertNotEqual(store.state["threads"]["T01"]["status"], "done")
        self.assertEqual(len(self.messages()), 1)

    def test_a_running_thread_stops_and_closes_when_user_closes_it(self):
        store.state["threads"]["T01"]["run"] = "running"
        stopped = []
        self.addCleanup(setattr, runs, "stop_run", runs.stop_run)
        runs.stop_run = lambda tid: stopped.append(tid)
        code, _out = post("/api/send", {"thread": "T01", "text": "close this"})
        self.assertEqual(code, 200)
        self.assertEqual(stopped, ["T01"])
        self.assertEqual(store.state["threads"]["T01"]["status"], "done")

    def test_an_agents_words_never_close_a_thread(self):
        for who in ("ORCH", "T09", ""):
            with self.subTest(who):
                _code, _ = post("/api/send", {"thread": "T01", "text": "close this"}, cookie=False, agent=who)
                self.assertEqual(store.state["threads"]["T01"]["status"], "need")

    def test_the_orchestrators_row_is_never_closed_by_words(self):
        code, _ = post("/api/send", {"thread": "ORCH", "text": "close this"})
        self.assertEqual(code, 200)
        f = config.DATA / "decisions.jsonl"
        d = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []
        self.assertNotIn("close-in-words", [x.get("decision") for x in d if x.get("thread") == "ORCH"])    # a message, as before


if __name__ == "__main__":
    unittest.main()
