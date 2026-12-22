"""A thread on hold: the reply to a stop order is never answered with a continue (11 Dec: threads told "Stop now ...
move to the cloud" were sent "Resume ..." right after their reply), nothing the board or an agent makes reaches a held
thread, and the orchestrator's hold / release calls.
Run:  python -I tests\\test_hold.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hold-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, decider, decisions, holds, limits, orch, policy, runs, store, summaries, textrules, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"
ORCH_PROMPT = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")

# the orchestrator's message to T114 on 11 Dec, and the engine's answer to the thread's reply
STOP = ("Orchestrator: Stop now. The user wants this task to run in the cloud (claude --cloud) instead of on this PC. "
        "Do only this, then end: commit, push, reply with branch and HEAD.")
REPLY = ("Committed and pushed.\nDONE: committed and pushed fix/x at 1a2b3c4\nLEFT: the rest of the task, now in the cloud\n"
         "NEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none")
RESUME = ("DECISION: continue\nREASON: the stop order was a one-off to move to the cloud and is not a user limit\n"
          "MESSAGE: Resume the task: run the remaining tests in tests/test_api.py and report the result.")


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def _opts(path, body, cookie=True, origin=None, agent=""):
    return locals()          # the old FakeRequest signature, kept so every call site reads the same


def call(path, body, *_a, **_kw):
    o = _opts(path, body, *_a, **_kw)
    cookie = o.get("cookie", o.get("signed", o.get("user", o.get("token", True))))
    agent = o.get("agent", "")
    body = {"via": "typed", **body}
    return _post(path, body, cookie=bool(cookie), agent=agent, origin=o.get("origin") or True)


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.started, self.engine_calls, self.stopped = [], [], []
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append(msg)),
                                (runs, "stop_run", lambda tid, by="user": self.stopped.append(tid)),
                                (summaries, "summarize", lambda msg: None),
                                (store, "save_and_push", lambda *a, **k: None),
                                (decider, "ENGINE", self.fake_engine)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        self.reply = RESUME
        for tid in ("T114", "T2", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "finish the api", "cwd": str(TMP),
                                           "driver": "board", "status": "need", "run": "idle", "options": [], "needs": ""}

    def fake_engine(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return self.reply, {"secs": 0.1, "usage": {"input_tokens": 1}}

    def answered(self, tid="T114", text="go", answer=REPLY, **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": tid, "text": text, "at": stamp(60), "state": "answered",
             "answer": answer, "startedAt": stamp(60), "answeredAt": stamp(), "cost": 0.1, **kw}
        store.state["messages"].append(m)
        return m

    def decide(self, msg, tid="T114"):
        store.state["threads"][tid]["deciding"] = True
        return decisions.decide_next(tid, msg, textrules.parse_summary(msg["answer"]))

    def kinds(self, tid="T114"):
        return [d["decision"] for d in store.recent_decisions(tid, n=999)]

    def assert_sent(self, resp, tid="T114", text=None):
        code, body = resp
        self.assertEqual(code, 200, body)
        self.assertTrue(body.get("ok"), body)
        self.assertTrue(body.get("queued"), body)
        mid = body.get("id")
        self.assertTrue(mid, body)
        msg = body.get("message")
        self.assertIsInstance(msg, dict)
        self.assertEqual((msg["id"], msg["thread"]), (mid, tid))
        if text is not None:
            self.assertEqual(msg["text"], text)
        th = body.get("thread")
        self.assertIsInstance(th, dict)
        self.assertEqual(th["id"], tid)
        return body


class StopOrder(Base):
    def send(self, text, flag=True, why=None, **kw):
        body = {"thread": "T114", "text": text, **({"stop_order": flag} if flag is not None else {}),
                **({"why": why} if why else {})}
        return call("/api/send", body, **({"cookie": False, "agent": "ORCH"} | kw))

    def test_a_stop_order_ends_the_run_and_starts_no_turn(self):
        """The orchestrator relays the user's stop order with stop_order: true to a running thread: the run ends as
        the stop button ends it, the order is queued as no prompt, and nothing is left that could answer it."""
        store.state["threads"]["T114"]["run"] = "running"
        store.procs["T114"] = object()
        store.state["messages"].append({"id": "q1", "thread": "T114", "text": "Orchestrator: carry on", "state": "queued",
                                        "principal": "orchestrator", "by_orch": True, "at": stamp(5)})
        code, out = self.send(STOP, why="moved to the cloud")
        self.assertEqual((code, out["stopped"], out["dropped"]), (200, True, 1), out)
        self.assertNotIn("message", out)
        self.assertEqual(self.stopped, ["T114"])                  # the run ended, once
        self.assertEqual(self.started, [])                       # no turn
        t = store.state["threads"]["T114"]
        self.assertEqual((t["hold"]["by"], t["hold"]["why"], t["hold"]["stop"]), ("orchestrator", "moved to the cloud", True))
        self.assertFalse([m for m in store.state["messages"] if m["state"] == "queued"])
        self.assertFalse([m for m in store.state["messages"] if STOP in str(m.get("text"))])   # the order is no prompt
        logged = [d for d in store.recent_decisions("T114", n=99) if d["decision"] == "hold"]
        self.assertTrue(logged and logged[-1]["stopped"], logged)

    def test_a_stop_order_to_an_idle_thread_holds_it_and_starts_no_turn(self):
        """T1372: a stop order held the thread with stop: false and queued "stop" as a prompt, which started a turn."""
        code, out = self.send(STOP)
        self.assertEqual((code, out["stopped"], out["hold"]["stop"]), (200, False, True), out)
        self.assertEqual((self.started, self.stopped), ([], []))
        t = store.state["threads"]["T114"]
        self.assertEqual(t["status"], "need")
        self.assertIn("Stop now", t["hold"]["why"])
        self.assertIsNone(threads.enqueue("T114", "Orchestrator: Resume the task.", by_orch=True, orch_kind="continue"))
        self.assertIsNone(threads.enqueue("T114", "continue where you stopped", auto=True, resumed=True))
        self.assertEqual(call("/api/send", {"thread": "T114", "text": "Scheduled: continue."}, cookie=False, agent="ORCH")[0], 409)
        self.assertEqual(self.started, [])

    def test_a_stop_order_to_a_finished_thread_changes_nothing(self):
        store.state["threads"]["T114"]["status"] = "done"
        code, out = self.send(STOP)
        self.assertEqual((code, out["stopped"], out["hold"]), (200, False, None), out)
        self.assertNotIn("hold", store.state["threads"]["T114"])
        self.assertEqual((self.started, self.stopped), ([], []))

    def test_stop_now_without_the_flag_is_no_hold(self):
        """The words are not read: "Stop now" without stop_order is an ordinary message, decided as any other."""
        self.assert_sent(self.send("Stop now.", flag=None), text="Stop now.")
        self.assertNotIn("hold", store.state["threads"]["T114"])
        msg = self.started[0]
        msg.update(state="answered", answer=REPLY, answeredAt=stamp())
        self.assertEqual(self.decide(msg), "continue")
        self.assertEqual(len(self.engine_calls), 1)
        self.assertNotIn("hold", store.state["threads"]["T114"])

    def test_who_may_send_a_stop_order(self):
        self.assertEqual(self.send(STOP, agent="T2")[0], 403)
        self.assertEqual(self.send(STOP, flag="yes")[0], 400)
        self.assertNotIn("hold", store.state["threads"]["T114"])
        self.assertEqual(self.send("Stop: I take over.", cookie=True, agent="")[0], 200)
        self.assertEqual(store.state["threads"]["T114"]["hold"]["by"], "user")   # the page's own: the user's hold
        self.assertEqual(self.send("Orchestrator: stop, again")[0], 409)          # the user holds it already

    def test_an_ordinary_reply_is_still_decided(self):
        self.reply = ("DECISION: continue\nREASON: authority rule 1: local work inside the goal\n"
                      "MESSAGE: Run pytest tests/test_api.py and fix what fails, then report.")
        self.assertEqual(self.decide(self.answered(text="add the /items route")), "continue")
        self.assertEqual(len(self.started), 1)
        self.assertNotIn("hold", store.state["threads"]["T114"])


class Held(Base):
    def setUp(self):
        super().setUp()
        with store.lock:
            holds.put("T114", store.state["threads"]["T114"], "moved to the cloud", "orchestrator")

    def test_a_held_thread_is_not_decided(self):
        self.assertEqual(self.decide(self.answered(text="add the /items route")), "held")
        self.assertEqual(self.engine_calls, [])
        self.assertEqual(self.started, [])

    def test_nothing_the_board_makes_reaches_it(self):
        for kind in ("continue", "notify", "probe", "review-fix", "review"):
            with self.subTest(kind=kind):
                self.assertIsNone(threads.enqueue("T114", f"Orchestrator: {kind} it", by_orch=True, orch_kind=kind))
        self.assertEqual(self.started, [])
        self.assertFalse([m for m in store.state["messages"] if m["thread"] == "T114"])
        self.assertIsNotNone(threads.enqueue("T2", "Orchestrator: go on", by_orch=True, orch_kind="continue"))

    def test_it_is_not_picked_to_be_decided_again(self):
        self.answered()
        self.answered(tid="T2")
        self.assertEqual([tid for tid, _ in decisions.waiting_threads()], ["T2"])

    def test_the_usage_limit_reset_does_not_start_it(self):
        msg = self.answered()
        store.state["threads"]["T114"]["limit"] = {"what": "run", "msg": msg["id"], "until": stamp(10)}
        self.assertEqual(limits.resume_due(), [])
        self.assertEqual(self.started, [])
        self.assertNotIn("limit", store.state["threads"]["T114"])

    def test_the_users_message_lifts_it(self):
        self.assert_sent(call("/api/send", {"thread": "T114", "text": "carry on here after all"}),
                         text="carry on here after all")
        self.assertNotIn("hold", store.state["threads"]["T114"])
        self.assertEqual(len(self.started), 1)
        self.assertIn("hold-lifted", self.kinds())

    def test_an_agents_message_is_refused(self):
        code, out = call("/api/send", {"thread": "T114", "text": "Orchestrator: resume"}, cookie=False, agent="ORCH")
        self.assertEqual(code, 409)
        self.assertIn("on hold", out["error"])
        self.assertEqual(self.started, [])
        self.assertIn("hold", store.state["threads"]["T114"])

    def test_the_orchestrator_is_told(self):
        with store.lock:
            line = orch.thread_now("T114")
        self.assertIn("on hold (moved to the cloud)", line)
        self.assertIn("Don't push it", line)


class GroupStop(Base):
    """One call stops every thread of a batch or of a repository."""

    def repo(self, name):
        d = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        (d / ".git").mkdir()
        (d / ".git" / "config").write_text(f'[remote "origin"]\n\turl = https://github.com/acme/{name}.git\n', encoding="utf-8")
        return str(d)

    def group(self):
        mine, other = self.repo("agentdb"), self.repo("elsewhere")
        for tid in ("T10", "T11", "T12", "T13", "T14"):
            store.state["threads"][tid] = {"id": tid, "title": tid, "goal": "g", "cwd": mine, "driver": "board",
                                           "status": "working", "run": "running", "options": [], "needs": "", "batch": "B1"}
            store.procs[tid] = object()
        store.state["threads"]["T12"].update(status="done", run="idle")          # finished: left alone
        store.procs.pop("T12")
        store.state["threads"]["T13"].update(cwd=other, batch="B2")              # another repository and batch
        store.state["threads"]["T14"].update(run="idle", status="need")          # idle: held, nothing to end
        store.procs.pop("T14")
        store.state["messages"].append({"id": "q1", "thread": "T11", "text": "Orchestrator: go on", "state": "queued",
                                        "principal": "orchestrator", "by_orch": True, "at": stamp()})

    def stop(self, **group):
        return call("/api/threads/hold", {"why": "all stopped", "stop": True, **group}, cookie=False, agent="ORCH")

    def check(self, out):
        self.assertEqual(out["threads"], ["T10", "T11", "T14"], out)
        self.assertEqual(out["stopped"], ["T10", "T11"])
        self.assertEqual(sorted(self.stopped), ["T10", "T11"])                    # every run ended once
        for tid in ("T10", "T11", "T14"):
            self.assertTrue(store.state["threads"][tid]["hold"]["stop"], tid)
        for tid in ("T12", "T13"):
            self.assertNotIn("hold", store.state["threads"][tid])
        self.assertEqual(self.started, [])
        self.assertEqual([m["state"] for m in store.state["messages"] if m["id"] == "q1"], ["deleted"])

    def test_a_batch_is_stopped_in_one_call(self):
        self.group()
        code, out = self.stop(batch="B1")
        self.assertEqual(code, 200, out)
        self.check(out)

    def test_a_repository_is_stopped_in_one_call(self):
        self.group()
        store.state["threads"]["T13"]["batch"] = "B1"
        code, out = self.stop(repo="Acme/AgentDB")
        self.assertEqual(code, 200, out)
        self.check(out)

    def test_a_second_call_ends_no_run_again(self):
        self.group()
        self.stop(batch="B1")
        for tid in ("T10", "T11"):
            store.procs.pop(tid, None)                     # the runs have ended
            store.state["threads"][tid]["run"] = "idle"
        code, out = self.stop(batch="B1")
        self.assertEqual((code, out["stopped"]), (200, []))
        self.assertEqual(sorted(self.stopped), ["T10", "T11"])

    def test_a_group_must_be_named_once(self):
        self.group()
        for group in ({}, {"batch": "B1", "repo": "acme/agentdb"}):
            self.assertEqual(self.stop(**group)[0], 400)
        self.assertEqual(self.stop(batch="nobody")[1]["threads"], [])
        self.assertEqual(self.stopped, [])

    def test_the_user_hold_stays_theirs_and_an_agent_may_not(self):
        self.group()
        store.state["threads"]["T10"]["hold"] = {"why": "mine", "by": "user", "at": stamp(), "stop": False}
        code, _out = self.stop(batch="B1")
        self.assertEqual(code, 200)
        self.assertEqual(store.state["threads"]["T10"]["hold"]["by"], "user")
        self.assertEqual(call("/api/threads/hold", {"batch": "B1", "why": "x", "stop": True}, cookie=False, agent="T2")[0], 403)


class Api(Base):
    def test_hold_with_stop_stops_the_run_and_drops_others_queued_messages(self):
        t = store.state["threads"]["T114"]
        t["run"], t["status"] = "running", "working"
        store.procs["T114"] = object()
        store.state["messages"] += [
            {"id": "q1", "thread": "T114", "text": "Orchestrator: resume", "state": "queued", "at": stamp(), "from_agent": True},
            {"principal": "user", "id": "q2", "thread": "T114", "text": "also fix the readme", "state": "queued", "at": stamp()}]
        code, out = call("/api/threads/hold", {"thread": "T114", "why": "moved to the cloud", "stop": True},
                         cookie=False, agent="ORCH")
        self.assertEqual(code, 200)
        self.assertEqual((out["stopped"], out["dropped"]), (True, 1))
        self.assertEqual(self.stopped, ["T114"])
        self.assertEqual({m["id"]: m["state"] for m in store.state["messages"]}, {"q1": "deleted", "q2": "queued"})
        self.assertEqual(t["hold"]["by"], "orchestrator")
        self.assertTrue(t["hold"]["stop"])

    def test_hold_without_stop_lets_the_run_finish(self):
        store.state["threads"]["T114"]["run"] = "running"
        store.procs["T114"] = object()
        store.state["messages"].append({"id": "q1", "thread": "T114", "text": "Orchestrator: commit and push",
                                        "state": "queued", "at": stamp(), "from_agent": True})
        code, out = call("/api/threads/hold", {"thread": "T114", "why": "moved to the cloud"}, cookie=False, agent="ORCH")
        self.assertEqual((code, out["stopped"], out["dropped"]), (200, False, 0))
        self.assertEqual(self.stopped, [])
        self.assertEqual(store.state["messages"][0]["state"], "queued")    # the last "commit and push" still runs

    def test_waiting_resume_action_lifts_user_hold_and_starts_once(self):
        t = store.state["threads"]["T114"]
        holds.put("T114", t, "stop all agents", "user", stop=True)
        code, out = call("/api/send", {"thread": "T114", "text": holds.RELEASE_TEXT})
        self.assertEqual(code, 200, out)
        self.assertNotIn("hold", t)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.started[0]["text"], holds.RELEASE_TEXT)

    def test_waiting_resume_action_preserves_scheduled_start(self):
        t = store.state["threads"]["T114"]
        t["startWhen"] = {"text": "CI finishes", "conditions": []}
        holds.put("T114", t, "stop all agents", "user", stop=True)
        code, out = call("/api/send", {"thread": "T114", "text": holds.RELEASE_TEXT})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["released"])
        self.assertNotIn("hold", t)
        self.assertEqual(t["startWhen"]["text"], "CI finishes")
        self.assertEqual(self.started, [])

    def test_release(self):
        call("/api/threads/hold", {"thread": "T114", "why": "moved to the cloud"}, cookie=False, agent="ORCH")
        self.assertEqual(call("/api/threads/release", {"thread": "T114"}, cookie=False, agent="ORCH"),
                         (200, {"ok": True, "released": True}))
        self.assertNotIn("hold", store.state["threads"]["T114"])
        self.assertEqual(self.started, [])                       # a release starts nothing by itself
        self.assertIn("hold-released", self.kinds())

    def test_a_hold_the_user_set_is_theirs_to_lift(self):
        self.assertEqual(call("/api/threads/hold", {"thread": "T114", "why": "later"})[0], 200)
        self.assertEqual(call("/api/threads/release", {"thread": "T114"}, cookie=False, agent="ORCH")[0], 403)
        self.assertEqual(call("/api/threads/hold", {"thread": "T114", "why": "x"}, cookie=False, agent="ORCH")[0], 409)
        self.assertEqual(call("/api/threads/release", {"thread": "T114"})[0], 200)

    def test_who_may_call(self):
        self.assertEqual(call("/api/threads/hold", {"thread": "T114", "why": "x"}, cookie=False, agent="T2")[0], 403)
        self.assertEqual(call("/api/threads/hold", {"thread": "T114", "why": "x"}, origin="http://evil.example")[0], 403)
        self.assertEqual(call("/api/threads/hold", {"thread": "ORCH", "why": "x"}, cookie=False, agent="ORCH")[0], 400)
        self.assertEqual(call("/api/threads/hold", {"thread": "T114"}, cookie=False, agent="ORCH")[0], 400)
        self.assertEqual(call("/api/threads/hold", {"thread": "T114", "why": "x", "stop": "yes"}, cookie=False, agent="ORCH")[0], 400)
        self.assertNotIn("hold", store.state["threads"]["T114"])

    def test_the_routes_are_open_to_agents_and_their_curl_passes_the_policy(self):
        old = os.environ.get("BOARD_PORT")
        self.addCleanup(lambda: os.environ.pop("BOARD_PORT") if old is None else os.environ.update(BOARD_PORT=old))
        os.environ["BOARD_PORT"] = str(config.PORT)
        for route in ("hold", "release"):
            with self.subTest(route=route):
                self.assertIn(f"/api/threads/{route}", web.AGENT_PATHS)
                self.assertFalse(web.needs_user(f"/api/threads/{route}", {}))
                cmd = (f'curl -s -X POST http://127.0.0.1:{config.PORT}/api/threads/{route} -H "Origin: http://127.0.0.1:'
                       f'{config.PORT}" -H "Content-Type: application/json" -d "{{\\"thread\\":\\"T7\\"}}"')
                self.assertEqual(policy.board_own(cmd), [])

    def test_the_orchestrator_is_told_how(self):
        for part in ("/api/threads/hold", "/api/threads/release", '\\"stop\\":true', '\\"stop_order\\":true', "Never send a bare", "use only the POST calls shown here"):
            self.assertIn(part, ORCH_PROMPT)


if __name__ == "__main__":
    unittest.main()
