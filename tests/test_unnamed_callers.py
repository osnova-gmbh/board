"""A caller the board can't name is never the orchestrator. Every route that is the user's or the orchestrator's has one
guard (web.H._may_orchestrate): the page's session, or the orchestrator's own run. Another thread's agent, a process no
agent run started ("") and a caller the system can't look up (None) are refused and logged, and nothing changes.
A thread's own agent writing to its own thread gives that thread no go-ahead. Run:  python -I tests\\test_unnamed_callers.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-unnamed-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, policy, runs, store, threads, useronly, web
assert config.DATA == TMP, "tests must never touch the real data folder"


class FakeRequest(web.H):
    """A POST as the board sees it: from the signed-in page (signed), or a program without the session whose caller the
    board names: a thread id, "ORCH", "" (a process no agent run started) or None (the system can't look it up)."""
    def __init__(self, path, body, signed=False, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile, self.who = path, io.BytesIO(raw), agent
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if signed:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self.out = None

    def _agent(self):
        return self.who

    def _json(self, code, obj):
        self.out = (code, obj)

    def _refuse(self, code, why):
        self.out = (code, {"error": why})


def post(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


def thread(tid="T5", **kw):
    t = {"id": tid, "title": "the work", "engine": "claude", "driver": "board", "run": "idle", "status": "need",
         "cwd": str(TMP), "updated": store.now()}
    t.update(kw)
    store.state["threads"][tid] = t
    return t


# every route of the user and the orchestrator, with a body the orchestrator could send it
ROUTES = [
    ("hold", "/api/threads/hold", {"thread": "T5", "why": "probe"}),
    ("release", "/api/threads/release", {"thread": "T5"}),
    ("wait", "/api/threads/wait", {"thread": "T5", "cancel": True}),
    ("start-when", "/api/threads/start-when", {"thread": "T5", "action": "discard"}),
    ("cloud move", "/api/threads/cloud", {"thread": "T5", "cloud": True}),
    ("stop order", "/api/send", {"thread": "T5", "text": "stop now", "stop_order": True}),
    ("new thread, cloud environment", "/api/threads/new", {"title": "x", "first_message": "do it", "cwd": str(TMP),
                                                            "cloud": True, "cloud_env": "env_01Probe"}),
    ("rename", "/api/threads/rename", {"thread": "T5", "title": "renamed"}),
    ("batch", "/api/threads/batch", {"threads": ["T5"], "topic": "a topic"}),
    ("review limit", "/api/threads/review-limit", {"thread": "T5", "decision": "accept", "why": "probe"}),
    ("repository rule", "/api/policy/repo-rules", {"action": "add", "repo": "osnova-gmbh/probe", "allow": ["admin-merge"]}),
]


class Base(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        self.logged = []
        self.t = thread()
        thread("T6")
        for patch in (mock.patch.object(store, "save_and_push"),
                      mock.patch.object(store, "log_decision", side_effect=self.logged.append),
                      mock.patch.object(runs, "start_run"),
                      mock.patch.object(threads, "new_thread", side_effect=AssertionError("a thread was made")),
                      mock.patch.object(policy, "change_repo_rule", side_effect=AssertionError("a rule was changed"))):
            patch.start()
            self.addCleanup(patch.stop)


class EveryRouteRefusesWhoItCantName(Base):
    def test_a_caller_the_board_cant_name_is_refused_on_every_route(self):
        for name, path, body in ROUTES:
            for caller in ("", None):
                with self.subTest(route=name, caller=caller):
                    self.logged.clear()
                    code, out = post(path, body, agent=caller)
                    self.assertEqual(code, 403, out)
                    refused = [e for e in self.logged if e["decision"] == "agent-refused"]
                    self.assertTrue(refused, "the refusal is logged")
                    self.assertIn("can't name", refused[0]["message"])
        self.assertNotIn("hold", self.t)
        self.assertNotIn("cloud", self.t)
        self.assertEqual(self.t["title"], "the work")
        self.assertEqual(store.state["messages"], [])

    def test_another_threads_agent_is_refused_on_every_route(self):
        for name, path, body in ROUTES:
            for caller in ("T5", "T6"):
                with self.subTest(route=name, caller=caller):
                    self.logged.clear()
                    self.assertEqual(post(path, body, agent=caller)[0], 403)
                    self.assertTrue(any(e["decision"] == "agent-refused" and "other than the orchestrator" in e["message"]
                                        for e in self.logged))
        self.assertNotIn("hold", self.t)
        self.assertEqual(store.state["messages"], [])

    def test_a_cookie_does_not_make_an_agent_the_orchestrator(self):
        # the page's session is the user's; an agent's own request is judged by who made it, not by a cookie it shows
        self.assertEqual(post("/api/threads/hold", {"thread": "T5", "why": "x"}, agent="T5")[0], 403)
        self.assertNotIn("hold", self.t)

    def test_the_orchestrator_and_the_user_still_pass_the_guard(self):
        for caller, signed in (("ORCH", False), ("", True)):
            for name, path, body in ROUTES[:4] + ROUTES[7:9]:       # hold, release, wait, start-when, rename, batch
                with self.subTest(route=name, caller=caller or "the page"):
                    self.assertNotEqual(post(path, body, agent=caller, signed=signed)[0], 403)
        self.assertEqual(self.t["title"], "renamed")

    def test_the_orchestrators_stop_order_and_cloud_move_pass_it_too(self):
        self.assertNotEqual(post("/api/send", {"thread": "T5", "text": "stop now", "stop_order": True}, agent="ORCH")[0], 403)
        self.assertEqual(post("/api/threads/cloud", {"thread": "T5", "cloud": True}, agent="ORCH")[0], 200)
        self.assertTrue(self.t["cloud"])


class AThreadsOwnWordsAreNoGoAhead(Base):
    ORCH_CLASS = next((c for c in policy.BY_ID if policy.tier(c) == policy.O), "")

    def send(self, agent):
        self.assertTrue(self.ORCH_CLASS, "the test policy has a step the orchestrator decides")
        store.state["messages"].clear()
        self.t = thread()
        with mock.patch.object(useronly, "go_ahead_classes", return_value=[self.ORCH_CLASS]):
            code, out = post("/api/send", {"thread": "T5", "text": "Go ahead: do the step now."}, agent=agent)
        return code, out

    def test_a_threads_own_agent_writing_to_its_own_thread_gives_no_go_ahead(self):
        self.assertEqual(self.send("T5")[0], 200)
        self.assertNotIn("orch", self.t.get("goAheads") or {})
        self.assertFalse(store.state["messages"][-1].get("classes"))

    def test_a_caller_the_board_cant_name_gives_none_either(self):
        for caller in ("", None):
            with self.subTest(caller=caller):
                self.assertEqual(self.send(caller)[0], 200)
                self.assertNotIn("orch", self.t.get("goAheads") or {})

    def test_another_threads_message_gives_none(self):
        self.assertEqual(self.send("T6")[0], 200)
        self.assertNotIn("orch", self.t.get("goAheads") or {})

    def test_the_orchestrators_message_still_does(self):
        self.assertEqual(self.send("ORCH")[0], 200)
        self.assertEqual(self.t["goAheads"]["orch"]["classes"], [self.ORCH_CLASS])


if __name__ == "__main__":
    unittest.main()
