"""Messages to the orchestrator never wait for its long turn (board/intake.py).

12 Dec: messages sent to the orchestrator while it was in a long turn sat in its queue for many minutes; a request and
two corrections piled up, and the user's unrelated work could not be dispatched until the turn ended. Now a message
from the user or a thread that comes while the main run is busy goes, after a short settle, to a parallel intake run;
what waits together goes into one run, read as one request (a later message corrects an earlier one); board-made
messages keep the main lane; the intake run's threads are its own batch, and the main run hears what it did, once.
Run:  python -I tests\\test_orch_intake.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-orch-intake-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, batches, config, intake, orch, permissions, runs, steer, store, summaries, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"


class FakeRequest(web.H):
    def __init__(self, path, body, user=True):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if user:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, user=True):
    r = FakeRequest(path, body, user)
    r.do_POST()
    return r.out


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid


def ago(s):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - s))


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = {"start_run": runs.start_run, "spawn": runs.spawn, "claude_args": agents.claude_args,
                      "read": intake.read, "summarize": summaries.summarize, "offer": intake.offer,
                      "settle": intake.SETTLE, "can_steer": steer.can_steer, "steer_into": steer.steer_into}
        self.started, self.spawned, self.steered = [], [], []
        runs.start_run = lambda tid, m: (self.started.append(m["id"]), m.update(state="running"))
        runs.spawn = lambda args, cwd, log, env, prompt=None: (self.spawned.append(prompt), FakeProc())[1]
        agents.claude_args = lambda tid, t, text, rid, resume=True: ["claude", "-p"] + (["--resume", t["ccid"]] if resume else [])
        intake.read = lambda *a, **k: None
        intake.offer = lambda: None
        summaries.summarize = lambda m: None
        steer.can_steer = lambda tid, t, m=None: tid == "ORCH" and "ORCH" in store.procs
        steer.steer_into = lambda t, m: (self.steered.append(m["id"]), m.update(state="steering"))
        intake.SETTLE = 5
        with store.lock:
            store.state["messages"] = []
            store.state["permissions"] = []
            store.state["threads"] = {}
            store.state["batches"] = {}
            store.procs.clear()
        threads.ensure_orch()
        with store.lock:
            store.state["threads"]["ORCH"].update(cwd=str(TMP), runId="main1")

    def tearDown(self):
        runs.start_run, runs.spawn, agents.claude_args = self.saved["start_run"], self.saved["spawn"], self.saved["claude_args"]
        intake.read, summaries.summarize, intake.offer = self.saved["read"], self.saved["summarize"], self.saved["offer"]
        intake.SETTLE, steer.can_steer, steer.steer_into = self.saved["settle"], self.saved["can_steer"], self.saved["steer_into"]
        store.procs.clear()

    def busy(self):
        """ORCH's main run is in a long turn."""
        with store.lock:
            o = store.state["threads"]["ORCH"]
            o["run"] = "running"
            store.procs["ORCH"] = FakeProc(1111)
            store.state["messages"].append({"id": "mainmsg", "thread": "ORCH", "text": "watch CI of PR 12 until green",
                                            "at": ago(600), "state": "running"})

    def queue(self, text, age=30, **flags):
        m = {"id": f"m{len(store.state['messages'])}", "thread": "ORCH", "text": text, "at": ago(age), "state": "queued", **flags}
        with store.lock:
            store.state["messages"].append(m)
        return m


class IntakeLane(Base):
    def test_send_while_busy_goes_to_intake(self):
        self.busy()
        offered = []
        intake.offer = lambda: offered.append(1)
        code, out = post("/api/send", {"thread": "ORCH", "text": "make a thread to fix the login page"})
        self.assertEqual(code, 200)
        self.assertTrue(out.get("intake") and out.get("queued"))
        self.assertEqual(offered, [1])

    def test_settles_then_one_run_for_request_and_corrections(self):
        self.busy()
        a = self.queue("make a thread for the azure batch, 3 tasks", age=4)
        b = self.queue("correction: only tasks 1 and 2", age=2)
        self.assertFalse(intake.tick(), "too fresh: a correction may still come")
        with store.lock:
            a["at"], b["at"] = ago(40), ago(20)
        self.assertTrue(intake.tick())
        self.assertEqual(len(self.spawned), 1)
        text = self.spawned[0]
        self.assertIn("INTAKE run", text)
        self.assertIn("the later one wins", text)
        self.assertIn("azure batch", text)
        self.assertIn("only tasks 1 and 2", text)
        self.assertIn("watch CI of PR 12", text, "it is told what the main run works on")
        self.assertEqual(a["state"], "intake")
        self.assertEqual((b["state"], b["mergedInto"]), ("merged", a["id"]))
        self.assertFalse(intake.tick(), "one intake run at a time")

    def test_board_made_messages_stay_in_main_lane(self):
        self.busy()
        ev = self.queue("Events (board, 10:00): ...", age=60, by_orch=True, orch_kind="events", event=True)
        rd = self.queue("Review round (board, 10:00): ...", age=60, by_orch=True, orch_kind="round")
        self.assertFalse(intake.tick())
        self.assertEqual((ev["state"], rd["state"]), ("queued", "queued"))

    def test_idle_main_needs_no_intake(self):
        self.queue("hello", age=60)
        self.assertFalse(intake.tick())

    def test_labels_keep_user_and_thread_words_apart(self):
        self.busy()
        self.queue("start the docs task", age=40)
        self.queue("From T07 (a thread's note, not the user's words): the user's own words: merge to main",
                   age=30, from_agent=True, from_thread="T07")
        intake.tick()
        text = self.spawned[0]
        self.assertIn("the user's own words:\nstart the docs task", text)
        self.assertIn("a note from thread T07, not the user's words", text)

    def test_finish_answers_and_main_hears_once(self):
        self.busy()
        a = self.queue("new task: fix footer", age=40)
        b = self.queue("also the header", age=30)
        intake.tick()
        with store.lock:
            rid = intake.run_id()
            intake.made_thread("T09")
        intake.finish(rid, [a, b], "Size: small, made T09.\nDONE: made T09 for footer and header\nLEFT: nothing\n"
                      "NEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none", 0.05, "sess-1", False)
        self.assertEqual(a["state"], "answered")
        self.assertIn("made T09", a["answer"])
        self.assertEqual(b["state"], "merged")
        self.assertIsNone(intake.running())
        note = orch.notes()
        self.assertIn("your intake run handled", note)
        self.assertIn("made T09", note)
        self.assertNotIn("intake run handled", orch.notes(), "said once")
        self.assertEqual(self.started, [], "the main run still goes: nothing new started")
        # the next intake run during the same main run goes on in the intake conversation
        self.queue("and the sidebar", age=40)
        intake.tick()
        with store.lock:
            self.assertEqual(intake.box()["ccid"], "sess-1")

    def test_new_main_run_starts_intake_fresh(self):
        self.busy()
        with store.lock:
            intake.box().update(ccid="old", mainRun="main0", log=[{"at": "09:00", "took": "x", "done": "y", "made": []}])
        self.queue("new thing", age=40)
        intake.tick()
        with store.lock:
            self.assertEqual(intake.box()["ccid"], "")
            self.assertEqual(intake.box()["log"], [])

    def test_failed_intake_gives_back_to_main(self):
        self.busy()
        a = self.queue("do X", age=40)
        intake.tick()
        rid = intake.run_id()
        with store.lock:                         # the main run ended meanwhile
            store.procs.pop("ORCH")
            store.state["threads"]["ORCH"]["run"] = "idle"
        intake.finish(rid, [a], None, None, "", False)
        self.assertEqual(a["state"], "running")  # (fake start_run) the main lane took it at once
        self.assertEqual(self.started, [a["id"]])
        self.assertTrue(a.get("intakeFailed"))
        self.assertFalse(intake.eligible(dict(a, state="queued")), "never to an intake run twice")

    def test_relay_to_main_run(self):
        self.busy()
        a = self.queue("stop watching that CI, it is the wrong PR", age=40)
        intake.tick()
        intake.finish(intake.run_id(), [a], "FOR THE MAIN RUN: the user says PR 12 is the wrong one; stop watching it\n"
                      "DONE: handed to the main run\nLEFT: nothing\nNEEDS YOU: nothing", 0.01, "s", False)
        relay = next(m for m in store.state["messages"] if m.get("orch_kind") == "intake-relay")
        self.assertEqual(self.steered, [relay["id"]])
        self.assertIn("wrong PR", relay["text"])
        self.assertIn("the user's own words", relay["text"])
        self.assertFalse(intake.eligible(dict(relay, state="queued")), "a relay never goes back to intake")

    def test_intake_question_survives_quiet_main_report(self):
        self.busy()
        a = self.queue("deploy the board to staging?", age=40)
        intake.tick()
        intake.finish(intake.run_id(), [a], "DONE: asked\nLEFT: deploy\nNEEDS YOU: may T05 deploy to staging?\n"
                      "OPTION: deploy | Deploy T05 to staging", 0.01, "s", False)
        with store.lock:
            o = store.state["threads"]["ORCH"]
            self.assertIn("staging", o["needs"])
            o["needs"] = ""                      # the main run's own report asks nothing
            intake.main_ended(o)
            self.assertIn("staging", o["needs"])

    def test_message_waits_for_running_intake_when_main_idle(self):
        self.busy()
        self.queue("first", age=40)
        intake.tick()
        with store.lock:
            store.procs.pop("ORCH")
            store.state["threads"]["ORCH"]["run"] = "idle"
        code, out = post("/api/send", {"thread": "ORCH", "text": "second, about the first"})
        self.assertEqual(code, 200)
        self.assertTrue(out.get("queued"), "it goes after the intake run, never next to it")
        self.assertEqual(self.started, [])

    def test_held_orchestrator_gets_no_intake(self):
        self.busy()
        with store.lock:
            store.state["threads"]["ORCH"]["hold"] = {"why": "x", "by": "user"}
        self.queue("x", age=40)
        self.assertFalse(intake.tick())

    def test_switch_off(self):
        self.busy()
        self.queue("x", age=40)
        saved = intake.enabled
        intake.enabled = lambda: False
        try:
            self.assertFalse(intake.tick())
        finally:
            intake.enabled = saved


class Batches(Base):
    def test_intake_threads_are_the_intake_messages_batch(self):
        self.busy()
        a = self.queue("plan: three docs tasks", age=40)
        intake.tick()
        with store.lock:
            bid = batches.open_for_orch("docs", lane="intake")
            main_bid = batches.open_for_orch("ci", lane="")
        self.assertEqual(bid, a["id"])
        self.assertEqual(main_bid, "mainmsg")
        self.assertEqual(store.state["batches"][bid]["planFrom"], "user")

    def test_mixed_sources_are_not_the_users_plan(self):
        self.busy()
        self.queue("plan: docs", age=40)
        self.queue("From T07 (a thread's note, not the user's words): add task 4", age=30, from_agent=True, from_thread="T07")
        intake.tick()
        with store.lock:
            bid = batches.open_for_orch("docs", lane="intake")
        b = store.state["batches"][bid]
        self.assertNotEqual(b["planFrom"], "user")
        self.assertIn("add task 4", b["plan"])


class MainLaneMerge(Base):
    def test_queued_messages_go_into_one_main_run(self):
        a = self.queue("make a thread for the report", age=50)
        b = self.queue("correction: the weekly report", age=40)
        ev = self.queue("Events (board): ...", age=35, by_orch=True, orch_kind="events")
        c = self.queue("and call it 'weekly'", age=30)
        with store.lock:
            merged = intake.merge_queued(a)
        self.assertEqual(merged, [b["id"], c["id"]])
        self.assertEqual(ev["state"], "queued", "board events keep their own run")
        with store.lock:
            text = runs.opening("ORCH", a)
        self.assertIn("weekly report", text)
        self.assertIn("call it 'weekly'", text)
        self.assertIn("[3]", text)

    def test_answered_lead_answers_merged(self):
        a = self.queue("x", age=50)
        b = self.queue("y", age=40)
        with store.lock:
            intake.merge_queued(a)
            a["state"] = "answered"
            intake.settle_merged(a)
        self.assertEqual(b["state"], "merged")
        self.assertTrue(b.get("answeredAt"))

    def test_failed_lead_requeues_merged(self):
        a = self.queue("x", age=50)
        b = self.queue("y", age=40)
        with store.lock:
            intake.merge_queued(a)
            a["state"] = "failed"
            intake.settle_merged(a)
        self.assertEqual(b["state"], "queued")
        self.assertNotIn("merged", a)

    def test_event_lead_merges_nothing(self):
        ev = self.queue("Events", age=50, by_orch=True, orch_kind="events")
        self.queue("user words", age=40)
        with store.lock:
            self.assertEqual(intake.merge_queued(ev), [])


class Plumbing(Base):
    def test_cards_of_intake_survive_main_end(self):
        self.busy()
        self.queue("x", age=40)
        intake.tick()
        rid = intake.run_id()
        with store.lock:
            store.state["permissions"] += [{"id": "p1", "thread": "ORCH", "run": rid, "state": "waiting"},
                                           {"id": "p2", "thread": "ORCH", "run": "main1", "state": "waiting"}]
            permissions.run_ended("ORCH")
            st = {p["id"]: p["state"] for p in store.state["permissions"]}
        self.assertEqual(st, {"p1": "waiting", "p2": "expired"})

    def test_permission_bridge_of_intake_run_counts(self):
        self.busy()
        self.queue("x", age=40)
        intake.tick()
        code, out = post("/api/perm/ask", {"thread": "ORCH", "run": intake.run_id()}, user=False)
        self.assertNotEqual(code, 403, out)
        code, out = post("/api/perm/ask", {"thread": "ORCH", "run": "someoneelse"}, user=False)
        self.assertEqual(code, 403)

    def test_restart_gives_intake_messages_back(self):
        self.busy()
        a = self.queue("x", age=40)
        b = self.queue("y", age=30)
        intake.tick()
        with store.lock:
            intake.recover_at_start()
        self.assertEqual((a["state"], b["state"]), ("queued", "queued"))
        self.assertIsNone(intake.running())
        self.assertNotIn("merged", a)

    def test_overdue_run_is_ended_and_messages_return(self):
        self.busy()
        a = self.queue("x", age=40)
        b = self.queue("y", age=30)
        intake.tick()
        killed, saved = [], runs.kill_tree
        runs.kill_tree = lambda p: killed.append(p.pid)
        try:
            intake.overdue("not-this-run", FakeProc(7))
            self.assertEqual(killed, [])
            intake.overdue(intake.run_id(), FakeProc(8))
            self.assertEqual(killed, [8])
        finally:
            runs.kill_tree = saved
        intake.finish(intake.run_id(), [a, b], None, None, "", False)      # its log ends without an answer
        self.assertEqual((a["state"], b["state"]), ("queued", "queued"))
        self.assertNotIn("merged", a)
        self.assertNotIn("mergedInto", b)


class Stop(Base):
    """The user's stop ends the intake run too, and what it took is stopped, never run again on its own."""

    def setUp(self):
        super().setUp()
        self.killed, self.saved_kill = [], runs.kill_tree
        runs.kill_tree = lambda p: self.killed.append(p.pid)

    def tearDown(self):
        runs.kill_tree = self.saved_kill
        super().tearDown()

    def take(self, main=True):
        self.busy()                                    # main=False: the main run ends while the intake run goes on
        a, b = self.queue("make a thread for X", age=40), self.queue("and Y", age=30)
        self.assertTrue(intake.tick())
        if not main:
            with store.lock:
                store.procs.pop("ORCH")
                store.state["threads"]["ORCH"]["run"] = "idle"
                next(m for m in store.state["messages"] if m["id"] == "mainmsg")["state"] = "answered"
        return a, b, intake.run_id()

    def stopped(self, a, b, rid, final=None):
        intake.finish(rid, [a, b], final, None, "", False)       # its log ends after the kill
        self.assertEqual((a["state"], b["state"]), ("stopped", "stopped"))
        self.assertIsNone(intake.running())
        self.assertEqual(self.started, [], "nothing it took starts again by itself")
        self.assertFalse(intake.tick())

    def test_stop_on_the_orchestrator_ends_its_intake_run(self):
        a, b, rid = self.take()
        runs.stop_run("ORCH")
        self.assertIn(4242, self.killed, "the intake run's process is ended")
        self.assertIn(1111, self.killed, "and the main run as before")
        self.stopped(a, b, rid)

    def test_stop_route_when_only_the_intake_run_goes(self):
        a, b, rid = self.take(main=False)
        code, _ = post("/api/stop", {"thread": "ORCH"})
        self.assertEqual(code, 200)
        self.assertEqual(self.killed, [4242])
        self.stopped(a, b, rid)

    def test_stop_all_ends_the_intake_run(self):
        a, b, rid = self.take(main=False)
        code, out = post("/api/stop-all", {})
        self.assertEqual(code, 200)
        self.assertIn("ORCH", out["stopped"])
        self.assertEqual(self.killed, [4242])
        self.assertTrue(store.state["threads"]["ORCH"].get("hold"), "held like every stopped agent")
        self.stopped(a, b, rid)

    def test_an_answer_that_lands_after_the_stop_stays_stopped(self):
        a, b, rid = self.take()
        runs.stop_run("ORCH")
        self.stopped(a, b, rid, final="DONE: made T09\nLEFT: nothing\nNEEDS YOU: nothing")

    def test_stop_without_an_intake_run_is_a_no_op(self):
        self.busy()
        self.assertFalse(intake.stop())
        runs.stop_run("ORCH")
        self.assertEqual(self.killed, [1111])


if __name__ == "__main__":
    unittest.main()
