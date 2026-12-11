"""Batches: the threads the orchestrator makes in one run share a batch id and the plan, see their siblings in their
prompts, get a "compare with the batch" button, send the orchestrator notes, and the orchestrator hears once when
every thread of the batch has finished.
Run:  python -I tests\\test_batches.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-batches-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import batches, config, events, orch, prompts, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"
ORCH_PROMPT = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
PLAN = "Plan: build the shop. Task 1: the cart API. Task 2: the cart page. Task 3: the checkout."


class FakeRequest(web.H):
    def __init__(self, path, body, cookie=True, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


class Batches(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orchestrator", "goal": "g", "status": "working",
                                          "run": "running", "cwd": str(TMP), "driver": "board"}
        store.state["messages"].append({"id": "orchmsg01", "thread": "ORCH", "text": PLAN, "at": store.now(),
                                        "state": "running"})
        self.started = []
        for mod, name, fn in ((store, "save_and_push", lambda *a, **k: None),
                              (runs, "start_run", lambda tid, msg: self.started.append(tid))):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fn)

    def new(self, title, **kw):
        code, out = post("/api/threads/new", {"title": title, "cwd": str(TMP), "first_message": f"do {title}"}, **kw)
        self.assertEqual(200, code, out)
        return out["thread"]

    def orch_new(self, title):
        return self.new(title, cookie=False, agent="ORCH")

    def test_threads_of_one_orchestrator_run_share_the_batch_and_the_plan(self):
        a, b, c = self.orch_new("cart api"), self.orch_new("cart page"), self.orch_new("checkout")
        th = store.state["threads"]
        self.assertEqual({"orchmsg01"}, {th[a]["batch"], th[b]["batch"], th[c]["batch"]})
        self.assertEqual(PLAN, store.state["batches"]["orchmsg01"]["plan"])
        self.assertEqual([a, b, c], batches.members("orchmsg01"))
        self.assertEqual([a, b, c], self.started, "batch threads still start at once")

    def test_the_users_threads_and_other_agents_threads_are_no_batch(self):
        mine = self.new("my own thread")
        agent_made = self.new("from a thread", cookie=False, agent="T03")
        unknown = self.new("who knows", cookie=False, agent=None)
        for tid in (mine, agent_made, unknown):
            self.assertNotIn("batch", store.state["threads"][tid])
        self.assertFalse(store.state.get("batches"))

    def test_a_new_orchestrator_run_starts_a_new_batch(self):
        a = self.orch_new("first")
        store.state["messages"][0]["state"] = "answered"
        store.state["messages"].append({"id": "orchmsg02", "thread": "ORCH", "text": "another plan", "at": store.now(),
                                        "state": "running"})
        b = self.orch_new("second")
        self.assertEqual("orchmsg01", store.state["threads"][a]["batch"])
        self.assertEqual("orchmsg02", store.state["threads"][b]["batch"])
        next(m for m in store.state["messages"] if m["id"] == "orchmsg02")["state"] = "answered"
        c = self.orch_new("orch idle")          # no running orchestrator message: no batch to join
        self.assertNotIn("batch", store.state["threads"][c])

    def test_prompt_shows_the_plan_the_siblings_and_the_note_route(self):
        a, b = self.orch_new("cart api"), self.orch_new("cart page")
        store.state["threads"][b]["complete"] = True
        p = prompts.prompt_for(a, store.state["threads"][a])
        self.assertIn(PLAN, p)
        self.assertIn(f"- {b}: cart page | finished", p)
        self.assertIn("/api/send", p)
        self.assertIn(f"Batch note from {a}", p)
        self.assertIn('"thread": "ORCH"', p)
        self.assertIn("compare your work with your siblings", p)
        self.assertNotIn(f"- {a}:", p, "a thread is not its own sibling")
        mine = self.new("my own thread")
        self.assertNotIn("BATCH:", prompts.prompt_for(mine, store.state["threads"][mine]))

    def test_a_long_plan_is_cut_in_the_prompt(self):
        store.state["messages"][0]["text"] = "x" * 20000
        a = self.orch_new("big")
        self.assertEqual(batches.PLAN_MAX, len(store.state["batches"]["orchmsg01"]["plan"]))
        p = batches.prompt_rule(a, store.state["threads"][a])
        self.assertIn("(cut; the whole plan is in the board's state file)", p)
        self.assertLess(len(p), batches.PROMPT_PLAN_MAX + 3000)

    def test_compare_button_only_on_batch_threads_with_siblings_and_once(self):
        a = self.orch_new("cart api")
        t = store.state["threads"][a]
        self.assertEqual([], batches.with_compare(t, []), "no siblings yet: nothing to compare with")
        self.orch_new("cart page")
        opts = batches.with_compare(t, [{"label": "push it", "text": "push", "rec": True}])
        self.assertEqual(["push it", batches.COMPARE_LABEL], [o["label"] for o in opts])
        again = batches.with_compare(t, opts)
        self.assertEqual(1, sum(o.get("batch", False) for o in again))
        mine = self.new("my own thread")
        self.assertEqual([], batches.with_compare(store.state["threads"][mine], []))

    def test_orchestrator_hears_once_when_the_whole_batch_has_finished(self):
        a, b, c = self.orch_new("one"), self.orch_new("two"), self.orch_new("three")
        th = store.state["threads"]
        th[a]["complete"] = True
        th[b]["status"] = "done"
        self.assertEqual([], batches.watch(), "one thread still works")
        self.assertFalse(events.events_box()["pending"])
        th[c]["complete"] = True
        self.assertEqual(["orchmsg01"], batches.watch())
        ev = events.events_box()["pending"]
        self.assertEqual(1, len(ev))
        self.assertEqual("batch", ev[0]["decision"])
        self.assertIn(f"({a}, {b}, {c})", ev[0]["line"])
        self.assertIn("follow-up thread", ev[0]["line"])
        self.assertEqual("soon", ev[0]["level"])
        self.assertEqual([], batches.watch(), "told once")
        self.assertEqual(1, len(events.events_box()["pending"]))
        ev[0]["at"] = time.time() - 3600
        store.state["messages"][0]["state"] = "answered"
        sent = []
        self.addCleanup(setattr, orch.threads, "enqueue", orch.threads.enqueue)
        orch.threads.enqueue = lambda tid, text, **k: sent.append(text)
        store.state["threads"]["ORCH"]["run"] = "idle"
        orch.flush_events()
        self.assertTrue(sent and f"{c} batch finished: all 3 threads" in sent[0], sent)

    def test_a_single_thread_batch_sends_no_batch_event(self):
        a = self.orch_new("alone")
        store.state["threads"][a]["complete"] = True
        self.assertEqual([], batches.watch())

    def test_a_threads_note_to_the_orchestrator_is_marked_as_not_the_users(self):
        a = self.orch_new("cart api")
        store.state["messages"][0]["state"] = "answered"
        store.state["threads"]["ORCH"]["run"] = "idle"
        code, out = post("/api/send", {"thread": "ORCH", "text": f"Batch note from {a}: the page and the API disagree"},
                         cookie=False, agent=a)
        self.assertEqual(200, code, out)
        m = store.state["messages"][-1]
        self.assertTrue(m["text"].startswith(f"From {a} (a thread's note, not the user's words): Batch note from {a}"))
        self.assertEqual(a, m["from_thread"])
        code, out = post("/api/send", {"thread": "ORCH", "text": "my own words"})
        self.assertEqual(200, code, out)
        self.assertEqual("my own words", store.state["messages"][-1]["text"])
        self.assertNotIn("from_thread", store.state["messages"][-1])

    def test_orchestrator_prompt_explains_batches(self):
        for part in ("Batches: the threads you make in one run are one batch", "(a thread's note, not the user's words)",
                     "batch finished", "follow-up thread", "Don't ask the user about it"):
            self.assertIn(part, ORCH_PROMPT)


if __name__ == "__main__":
    unittest.main()
