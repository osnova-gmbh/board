"""Messages to the orchestrator never wait for its long turn (board/intake.py).

12 Dec: messages sent to the orchestrator while it was in a long turn sat in its queue for many minutes; a request and
two corrections piled up, and the user's unrelated work could not be dispatched until the turn ended. Now a message
from the user or a thread that comes while the main run is busy goes, after a short settle, to a parallel intake run;
what waits together goes into one run, read as one request (a later message corrects an earlier one); board events,
review rounds and CI-watch notes take the intake lane too when the threads they name are not the main run's, one lane
per thread at a time (other board-made messages keep the main lane); the intake run's threads are its own batch, and
the main run hears what it did, once.
Run:  python -I tests\\test_orch_intake.py
"""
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
from board import agents, batches, config, engines, intake, orch, permissions, runs, steer, store, summaries, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def post(path, body, user=True):
    return _post(path, {"via": "typed", **body}, cookie=bool(user))


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid


def ago(s):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - s))


class Base(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, agents, "engine_missing", agents.engine_missing)
        agents.engine_missing = lambda engine: ""
        self.saved = {"start_run": runs.start_run, "spawn": runs.spawn, "claude_args": engines.get(engines.CLAUDE).args,
                      "read": intake.read, "summarize": summaries.summarize, "offer": intake.offer,
                      "settle": intake.SETTLE, "can_steer": steer.can_steer, "steer_into": steer.steer_into,
                      "transcript": agents.claude_transcript, "setting": config.setting}
        self.started, self.spawned, self.steered, self.argv = [], [], [], []
        runs.start_run = lambda tid, m: (self.started.append(m["id"]), m.update(state="running"))
        runs.spawn = lambda args, cwd, log, env, prompt=None: (self.spawned.append(prompt), self.argv.append(list(args)),
                                                               FakeProc())[2]
        engines.get(engines.CLAUDE).args = lambda tid, t, text, rid, resume=True, fork_from="": (
            ["claude", "-p"] + (["--resume", fork_from, "--fork-session"] if fork_from
                                else ["--resume", t["ccid"]] if resume else []))
        agents.claude_transcript = lambda ccid: f"/x/{ccid}.jsonl" if ccid else ""
        store.DECISIONS_LOG.unlink(missing_ok=True)
        intake.read = lambda *a, **k: None
        intake.offer = lambda **kwargs: None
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
            # a local Claude orchestrator, as these tests describe: never the engine some settings file names
            store.state["threads"]["ORCH"].update(cwd=str(TMP), runId="main1", engine=engines.CLAUDE)

    def tearDown(self):
        runs.start_run, runs.spawn, engines.get(engines.CLAUDE).args = self.saved["start_run"], self.saved["spawn"], self.saved["claude_args"]
        intake.read, summaries.summarize, intake.offer = self.saved["read"], self.saved["summarize"], self.saved["offer"]
        intake.SETTLE, steer.can_steer, steer.steer_into = self.saved["settle"], self.saved["can_steer"], self.saved["steer_into"]
        agents.claude_transcript, config.setting = self.saved["transcript"], self.saved["setting"]
        store.procs.clear()

    def busy(self):
        """ORCH's main run is in a long turn."""
        with store.lock:
            o = store.state["threads"]["ORCH"]
            o["run"] = "running"
            store.procs["ORCH"] = FakeProc(1111)
            store.state["messages"].append({"id": "mainmsg", "thread": "ORCH", "text": "watch CI of PR 12 until green",
                                            "at": ago(600), "state": "running"})

    def decisions(self, name):
        if not store.DECISIONS_LOG.exists():
            return []
        rows = [json.loads(x) for x in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [r for r in rows if r.get("decision") == name]

    def queue(self, text, age=30, **flags):
        m = {"principal": "agent:unknown" if flags.get("from_agent") else "user", "id": f"m{len(store.state['messages'])}", "thread": "ORCH", "text": text, "at": ago(age), "state": "queued", **flags}
        with store.lock:
            store.state["messages"].append(m)
        return m


class IntakeLane(Base):
    def test_send_while_busy_goes_to_intake(self):
        self.busy()
        offered = []
        intake.offer = lambda *, immediate: offered.append(immediate)
        code, out = post("/api/send", {"thread": "ORCH", "text": "make a thread to fix the login page"})
        self.assertEqual(code, 200)
        self.assertTrue(out.get("intake") and out.get("queued"))
        self.assertEqual(offered, [True])
        self.assertEqual(out["settle_s"], 0)
        self.assertTrue(intake.tick())

    def test_stop_during_planning_prevents_spawn(self):
        self.busy()
        msg = self.queue("cancel before launch")
        driver = engines.get(engines.CLAUDE)
        plan = driver.args

        def cancel_before_launch(*args, **kwargs):
            argv = plan(*args, **kwargs)
            intake.stop()
            return argv

        driver.args = cancel_before_launch
        self.assertFalse(intake.tick())
        self.assertEqual(self.spawned, [])
        self.assertEqual(msg["state"], "stopped")
        self.assertIsNone(intake.running())

    def test_stop_during_spawn_kills_late_child_and_preserves_replacement(self):
        self.busy()
        old = self.queue("cancel during launch")
        children = []
        replacement = {}
        normal_spawn = runs.spawn

        def cancel_before_registration(args, cwd, log, env, prompt):
            # Put stop and replacement exactly between real process creation and PID registration.
            child = self.saved["spawn"]([sys.executable, "-c", "import time; time.sleep(60)"], cwd, log, env)
            children.append(child)
            self.addCleanup(child.kill)
            rid = intake.run_id()
            intake.stop()
            runs.spawn = normal_spawn
            fresh = self.queue("new request")
            intake.tick()
            replacement.update(old=rid, msg=fresh, rid=intake.run_id(), proc=intake._proc["p"])
            return child

        runs.spawn = cancel_before_registration
        self.assertFalse(intake.tick())
        self.assertEqual(len(children), 1)
        self.assertNotEqual(children[0].wait(timeout=5), 0)
        self.assertTrue(replacement["rid"])
        rid = replacement["old"]
        self.assertEqual(intake.finish(rid, [old], "FOR THE MAIN RUN: stale answer", 1, "old-session", False), "stopped")
        self.assertEqual(intake.finish(rid, [old], None, None, "", True), "stopped")
        intake.ended_by_stop(rid, [old])
        self.assertEqual(old["state"], "stopped")
        self.assertEqual(self.steered, [])
        self.assertEqual(self.decisions("intake-answered"), [])
        self.assertEqual(intake.run_id(), replacement["rid"])
        self.assertIs(intake._proc["p"], replacement["proc"])
        self.assertEqual(intake.pid(), replacement["proc"].pid)
        self.assertEqual(replacement["msg"]["state"], "intake")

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
        code, out = _post("/api/perm/ask", {"thread": "ORCH", "run": intake.run_id()}, agent="ORCH")
        self.assertNotEqual(code, 403, out)
        code, out = _post("/api/perm/ask", {"thread": "ORCH", "run": "someoneelse"}, agent="ORCH")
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
        self.assertTrue(store.state["threads"]["ORCH"].get("stopping"), "main process is still draining")
        code, out = post("/api/send", {"thread": "ORCH", "text": "fresh request", "via": "typed"})
        self.assertEqual(code, 200)
        self.assertFalse(out.get("intake") or out.get("steered"))
        fresh = next(m for m in store.state["messages"] if m["id"] == out["id"])
        self.assertEqual(fresh["state"], "queued")
        self.assertTrue(fresh["now"])

    def test_intake_cleanup_preserves_a_main_stop_already_in_progress(self):
        self.take()
        orch = store.state["threads"]["ORCH"]
        orch["stopping"] = True
        self.assertTrue(intake.stop())
        self.assertTrue(orch.get("stopping"))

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
        self.assertFalse(store.state["threads"]["ORCH"].get("hold"), "ORCH must never get a blocking stop-all hold")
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


MAIN_SID = "41098d8d-9346-4c1f-9b5f-acb482ec1689"
DONE = ("DONE: made T09\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none")


class Fork(Base):
    """An intake run is a fork of the main run's conversation (claude --resume <id> --fork-session), with the same
    guarantees as before; where it can't fork, it is today's separate run, logged."""

    def setUp(self):
        super().setUp()
        with store.lock:
            store.state["threads"]["ORCH"]["ccid"] = MAIN_SID

    def take(self, text="make a thread for the footer", **kw):
        self.busy()
        a = self.queue(text, age=40, **kw)
        self.assertTrue(intake.tick())
        return a

    def test_starts_as_a_fork_of_the_main_conversation(self):
        a = self.take()
        self.assertEqual(self.argv[0], ["claude", "-p", "--resume", MAIN_SID, "--fork-session"])
        self.assertEqual(self.argv[0].count("--resume"), 1)
        text = self.spawned[0]
        self.assertIn("a fork of your own conversation", text)
        self.assertNotIn("The main run works on:", text, "its history already says it")
        self.assertIn("make a thread for the footer", text)
        self.assertIn("FOR THE MAIN RUN:", text, "the hand-in is kept")
        self.assertIn("never watch CI, wait for a pull request, sleep or poll", text)
        self.assertEqual(len(self.decisions("intake-fork")), 1)
        self.assertEqual(self.decisions("intake-fork")[0]["from"], MAIN_SID)
        self.assertEqual(self.decisions("intake-fork-fallback"), [])
        with store.lock:
            self.assertEqual(store.state["threads"]["ORCH"]["ccid"], MAIN_SID, "the main run's conversation is untouched")
        self.assertEqual(a["state"], "intake")

    def test_the_fork_is_dropped_and_the_main_run_hears_once(self):
        a = self.take()
        rid = intake.run_id()
        with store.lock:
            intake.made_thread("T09")
        intake.finish(rid, [a], DONE, 0.4, "forked-sid", False,
                      {"input_tokens": 12, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 90000,
                       "output_tokens": 700})
        with store.lock:
            self.assertNotEqual(intake.box().get("ccid"), "forked-sid", "a fork is never resumed")
            self.assertEqual(store.state["threads"]["ORCH"]["ccid"], MAIN_SID)
        row = self.decisions("intake-answered")[0]
        self.assertTrue(row["fork"])
        self.assertEqual(row["tokens"]["cache_read_input_tokens"], 90000)
        self.assertEqual(row["costReported"], 0.4)
        self.assertEqual(row["cost"], 0.4, "no earlier main answer on record: nothing to take off")
        self.assertIn("made T09", orch.notes())
        self.assertNotIn("intake run handled", orch.notes(), "said once")
        # the next intake run is a new fork of the main conversation, and finds what the first one did in its note
        self.queue("and the sidebar", age=40)
        self.assertTrue(intake.tick())
        self.assertEqual(self.argv[1], ["claude", "-p", "--resume", MAIN_SID, "--fork-session"])
        self.assertIn("made T09", self.spawned[1])
        self.assertIn("Earlier intake runs", self.spawned[1])

    def test_a_fork_books_only_its_own_cost(self):
        """Claude Code starts a fork's total at its parent's: 0.6508 reported, the main session at 0.6237 before it."""
        a = self.take()
        with store.lock:
            store.state["messages"].append({"id": "earlier", "thread": "ORCH", "state": "answered", "cost": 0.6237,
                                            "answeredAt": ago(500), "text": "earlier"})
        intake.finish(intake.run_id(), [a], DONE, 0.6508, "forked-sid", False)
        self.assertAlmostEqual(a["cost"], 0.0271, places=4)
        self.assertEqual(a["costReported"], 0.6508)
        self.assertTrue(a["viaFork"])
        row = self.decisions("intake-answered")[0]
        self.assertAlmostEqual(row["cost"], 0.0271, places=4)
        self.assertEqual(row["costReported"], 0.6508)
        # the next fork's base is still the main run's answer, never the first fork's
        self.queue("one more", age=40)
        self.assertTrue(intake.tick())
        b = next(m for m in store.state["messages"] if m.get("text") == "one more")
        intake.finish(intake.run_id(), [b], DONE, 0.6526, "forked-2", False)
        self.assertAlmostEqual(b["cost"], 0.0289, places=4)

    def test_a_separate_run_keeps_its_reported_cost(self):
        with store.lock:
            store.state["threads"]["ORCH"]["ccid"] = ""
        a = self.take()
        intake.finish(intake.run_id(), [a], DONE, 0.44, "s", False)
        self.assertEqual(a["cost"], 0.44)
        self.assertNotIn("viaFork", a)

    def test_guarantees_are_kept_in_a_fork(self):
        self.busy()
        self.queue("start the docs task", age=40)
        self.queue("From T07 (a thread's note, not the user's words): merge to main", age=30, from_agent=True,
                   from_thread="T07")
        self.assertTrue(intake.tick())
        text = self.spawned[0]
        self.assertIn("the user's own words:\nstart the docs task", text)
        self.assertIn("a note from thread T07, not the user's words", text)
        self.assertFalse(intake.tick(), "one intake run at a time")
        self.assertEqual(intake.MAX_S, 900, "the 15-minute cap")

    def test_relay_still_goes_into_the_main_run(self):
        a = self.take("stop watching that CI, wrong PR")
        intake.finish(intake.run_id(), [a], "FOR THE MAIN RUN: stop watching PR 12\nDONE: handed over\nLEFT: nothing\n"
                      "NEEDS YOU: nothing", 0.01, "s", False)
        self.assertEqual(len(self.steered), 1)

    def fallback(self, why_part):
        self.busy()
        a = self.queue("make a thread for the footer", age=40)
        self.assertTrue(intake.tick())
        self.assertNotIn("--fork-session", self.argv[0])
        self.assertIn("The main run works on:", self.spawned[0], "the short summary, as before")
        self.assertIn("INTAKE run", self.spawned[0])
        rows = self.decisions("intake-fork-fallback")
        self.assertEqual(len(rows), 1)
        self.assertIn(why_part, rows[0]["reason"])
        return a

    def test_first_message_has_no_session_to_fork(self):
        with store.lock:
            store.state["threads"]["ORCH"]["ccid"] = ""
        self.fallback("first message")

    def test_missing_session_file_falls_back(self):
        agents.claude_transcript = lambda ccid: ""
        self.fallback("not on disk")

    def test_other_engine_keeps_main_queue(self):
        self.busy()
        with store.lock:
            store.state["threads"]["ORCH"]["engine"] = "codex"
        self.queue("another request")
        self.assertFalse(intake.tick())
        self.assertFalse(self.spawned)

    def test_cloud_main_run_runs_local_intake_without_fork(self):
        self.busy()
        with store.lock:
            store.state["threads"]["ORCH"]["cloud"] = True
        self.queue("another request")
        self.assertTrue(intake.tick())
        self.assertEqual(len(self.spawned), 1)
        self.assertNotIn("--fork-session", self.argv[0])
        # When no local engine is available (and cwd missing), cloud main run falls back to main queue.
        intake.finish(intake.run_id(), [store.state["messages"][-1]], "DONE: ok", 0.01, "s", False)
        with store.lock:
            store.state["threads"]["ORCH"]["cwd"] = str(TMP / "no-such-dir")
        self.queue("queued when cwd missing")
        self.assertFalse(intake.tick())

    def test_setting_switches_forking_off(self):
        saved = config.setting
        config.setting = lambda name, default=None: False if name == "orch_intake_fork" else saved(name, default)
        self.fallback("switched off")

    def test_fallback_goes_on_in_the_intake_conversation_as_before(self):
        with store.lock:
            store.state["threads"]["ORCH"]["ccid"] = ""
        a = self.take()
        intake.finish(intake.run_id(), [a], DONE, 0.05, "sess-1", False)
        with store.lock:
            self.assertEqual(intake.box()["ccid"], "sess-1")

    def test_a_fork_that_fails_is_retried_once_as_a_separate_run(self):
        a = self.take()
        first = intake.run_id()
        intake.finish(first, [a], None, None, "", False)           # the fork ended without an answer
        self.assertNotEqual(intake.run_id(), first, "a new run took over at once")
        self.assertEqual(a["state"], "intake", "its messages are not given back")
        self.assertEqual(len(self.argv), 2)
        self.assertNotIn("--fork-session", self.argv[1])
        self.assertIn("The main run works on:", self.spawned[1])
        rows = self.decisions("intake-fork-fallback")
        self.assertEqual(len(rows), 1)
        self.assertIn("forked intake run failed", rows[0]["reason"])
        self.assertEqual(self.started, [])
        intake.finish(intake.run_id(), [a], None, None, "", False)     # the separate run fails too: back to the main lane
        self.assertEqual(len(self.argv), 2, "never a third run")
        self.assertTrue(a.get("intakeFailed"))
        self.assertEqual(a["state"], "queued")

    def test_a_forked_error_result_is_retried_too(self):
        a = self.take()
        intake.finish(intake.run_id(), [a], "No conversation found with session ID", None, "", True)
        self.assertEqual(len(self.argv), 2)
        self.assertNotIn("--fork-session", self.argv[1])

    def test_a_dropped_fork_leaves_no_copy_of_the_history_on_disk(self):
        keep, fork = TMP / f"{MAIN_SID}.jsonl", TMP / "5e5e5e5e-0000-4000-8000-000000000001.jsonl"
        for f in (keep, fork):
            f.write_text("{}", encoding="utf-8")
        (TMP / fork.stem).mkdir()
        agents.claude_transcript = lambda sid: str(TMP / f"{sid}.jsonl") if (TMP / f"{sid}.jsonl").exists() else ""
        self.assertFalse(intake.drop_fork(MAIN_SID), "never the main run's own conversation")
        self.assertFalse(intake.drop_fork("../../evil"))
        self.assertFalse(intake.drop_fork(""))
        self.assertTrue(keep.exists())
        self.assertTrue(intake.drop_fork(fork.stem))
        self.assertFalse(fork.exists() or (TMP / fork.stem).exists())
        self.assertTrue(keep.exists())

    def test_an_overdue_fork_is_not_run_again(self):
        a = self.take()
        rid = intake.run_id()
        killed, saved = [], runs.kill_tree
        runs.kill_tree = lambda p: killed.append(p.pid)
        try:
            intake.overdue(rid, FakeProc(8))
        finally:
            runs.kill_tree = saved
        intake.finish(rid, [a], None, None, "", False)         # the killed run's log ends without an answer
        self.assertEqual(len(self.argv), 1, "no second run: the cap is 15 minutes, not 30")
        self.assertEqual(a["state"], "queued")
        self.assertTrue(a.get("intakeFailed"))
        self.assertEqual(self.decisions("intake-fork-fallback"), [])

    def test_the_cost_base_is_the_latest_main_answer(self):
        """After a session reset an older answer's total belongs to a conversation that is gone."""
        a = self.take()
        with store.lock:
            store.state["messages"] += [
                {"id": "old", "thread": "ORCH", "state": "answered", "cost": 9.0, "answeredAt": ago(5000), "text": "old"},
                {"id": "new", "thread": "ORCH", "state": "answered", "cost": 0.6, "answeredAt": ago(500), "text": "new"}]
        intake.finish(intake.run_id(), [a], DONE, 0.63, "f", False)
        self.assertAlmostEqual(a["cost"], 0.03, places=4)

    def test_a_fork_cut_off_by_a_restart_is_dropped_later(self):
        sid = "5e5e5e5e-0000-4000-8000-000000000002"
        f = TMP / f"{sid}.jsonl"
        f.write_text("{}", encoding="utf-8")
        agents.claude_transcript = lambda s: str(TMP / f"{s}.jsonl") if (TMP / f"{s}.jsonl").exists() else ""
        self.take()
        with store.lock:
            intake.running()["forkSid"] = sid
            intake.recover_at_start()
            self.assertIsNone(intake.running())
            self.assertEqual(intake.box()["orphans"], [sid])
        saved, locked = os.remove, [True]

        def remove(path):
            if locked[0]:
                raise PermissionError("in use")          # its process still holds the file
            saved(path)
        os.remove = remove
        try:
            intake.drop_orphans()
            self.assertTrue(f.exists())
            self.assertEqual(intake.box()["orphans"], [sid], "kept for the next try")
            locked[0] = False
            intake.drop_orphans()
        finally:
            os.remove = saved
        self.assertFalse(f.exists())
        self.assertEqual(intake.box()["orphans"], [])

    def test_a_copy_that_is_locked_when_the_fork_ends_is_dropped_on_a_later_pass(self):
        sid = "5e5e5e5e-0000-4000-8000-000000000003"
        f = TMP / f"{sid}.jsonl"
        f.write_text("{}", encoding="utf-8")
        agents.claude_transcript = lambda s: str(TMP / f"{s}.jsonl") if (TMP / f"{s}.jsonl").exists() else ""
        saved, locked = os.remove, [True]

        def remove(path):
            if locked[0]:
                raise PermissionError("in use")
            saved(path)
        os.remove = remove
        try:
            self.assertFalse(intake.drop_fork(sid))          # the normal path: right after the fork's last line
            self.assertEqual(intake.box()["orphans"], [sid])
            self.assertFalse(intake.drop_fork(sid))
            self.assertEqual(intake.box()["orphans"], [sid], "listed once")
            locked[0] = False
            self.assertFalse(intake.tick(), "the board's loop calls tick on every pass; nothing waits")
        finally:
            os.remove = saved
        self.assertFalse(f.exists())
        self.assertEqual(intake.box()["orphans"], [])

    def test_the_cost_base_matches_the_recorded_runs(self):
        """Recorded on a real board, a main run busy in a long step (its second run had started): the forks reported
        0.6508224 and 0.6526104, and the main session's last finished total was 0.623715. Rates fitted from the main
        run alone (1h cache write 8, read 0.2, output 20, input 4 dollars per million tokens) price the forks' own
        tokens; reported minus base must be that price, so a fork starts at the parent's LAST FINISHED total, not
        at what the running turn had spent."""
        rate = {"input_tokens": 4e-6, "cache_creation_input_tokens": 8e-6, "cache_read_input_tokens": 0.2e-6,
                "output_tokens": 20e-6}

        def price(u):
            return sum(rate[k] * u[k] for k in rate)
        main = price({"input_tokens": 4, "cache_creation_input_tokens": 74784, "cache_read_input_tokens": 71935,
                      "output_tokens": 552})
        self.assertAlmostEqual(main, 0.623715, places=3)
        for reported, tokens in ((0.6508224, {"input_tokens": 4, "cache_creation_input_tokens": 632,
                                              "cache_read_input_tokens": 92677, "output_tokens": 175}),
                                 (0.6526104, {"input_tokens": 4, "cache_creation_input_tokens": 863,
                                              "cache_read_input_tokens": 92677, "output_tokens": 172})):
            self.assertAlmostEqual(reported - 0.623715, price(tokens), places=3)
            a = {"id": "f", "thread": "ORCH", "state": "answered"}
            with store.lock:
                store.state["messages"].append({"id": "m", "thread": "ORCH", "state": "answered", "cost": 0.623715,
                                                "answeredAt": ago(100), "text": "main"})
                self.assertAlmostEqual(intake.own_cost(reported, a), price(tokens), places=3)
                store.state["messages"].pop()

    def test_stop_ends_a_fork_like_any_intake_run(self):
        a = self.take()
        killed, saved = [], runs.kill_tree
        runs.kill_tree = lambda p: killed.append(p.pid)
        try:
            runs.stop_run("ORCH")
        finally:
            runs.kill_tree = saved
        self.assertIn(4242, killed)
        intake.finish(intake.run_id() or "x", [a], None, None, "", False)
        self.assertEqual(a["state"], "stopped")
        self.assertEqual(len(self.argv), 1, "a stopped fork is not retried")


REPLAY = json.loads((HERE / "tests" / "fixtures" / "orch_lanes" / "busy_day.json").read_text(encoding="utf-8"))
NOTE_HEAD = {"events": "Events (board, 10:00)", "review-round": "Review round (board, 10:00)",
             "ci-watch": "CI watch (board, 10:00)"}


class BoardNotesLanes(Base):
    """Board events, review rounds and CI-watch notes go to the parallel lane; never two lanes on one thread."""

    def setUp(self):
        super().setUp()
        with store.lock:
            for k in ("T5", "T6", "T7"):
                store.state["threads"][k] = {"id": k, "title": k, "status": "running"}

    def note(self, kind, tid, age=30, **flags):
        return self.queue(f"{NOTE_HEAD[kind]}: 1 thread needs attention.\n- {tid} is red", age=age, by_orch=True,
                          event=True, auto=True, orch_kind=kind, **flags)

    def test_events_rounds_and_ci_watch_take_the_intake_lane(self):
        self.busy()
        ev, rd, ci = self.note("events", "T5", age=3), self.note("review-round", "T6"), self.note("ci-watch", "T7")
        self.assertTrue(intake.tick(), "no settle wait for board notes: they are batched already")
        self.assertEqual({ev["state"], rd["state"], ci["state"]}, {"intake", "merged"})
        self.assertEqual(intake.running()["claims"], ["T5", "T6", "T7"])
        text = self.spawned[0]
        self.assertIn("the board's own review-round note, not the user's words", text)
        self.assertIn("the main run leaves those threads to you", text)
        self.assertEqual(self.decisions("intake")[0]["claims"], ["T5", "T6", "T7"])

    def test_a_note_about_the_main_runs_thread_stays_in_the_main_lane(self):
        self.busy()
        with store.lock:
            store.state["messages"][0]["text"] = "watch CI of T5's pull request until green"
        mine, other = self.note("ci-watch", "T5"), self.note("events", "T6")
        self.assertTrue(intake.tick())
        self.assertEqual(mine["state"], "queued", "two lanes never act on one thread")
        self.assertEqual(other["state"], "intake")
        self.assertEqual(intake.running()["claims"], ["T6"])

    def test_a_note_naming_no_thread_stays_in_the_main_lane(self):
        self.busy()
        ev = self.queue("Events (board, 10:00): the board restarted", age=60, by_orch=True, orch_kind="events", event=True)
        self.assertFalse(intake.tick())
        self.assertEqual(ev["state"], "queued")

    def test_the_main_lane_leaves_a_claimed_thread_to_the_intake_run(self):
        self.busy()
        self.note("events", "T5")
        self.assertTrue(intake.tick())
        later, free = self.note("review-round", "T5", age=5), self.note("review-round", "T7", age=4)
        with store.lock:
            self.assertIs(runs._next_queued("ORCH"), free, "the main lane skips what the intake run holds")
            store.state["messages"].remove(free)
            self.assertIsNone(runs._next_queued("ORCH"))
            store.procs.pop("ORCH")
            store.state["threads"]["ORCH"]["run"] = "idle"
            store.state["messages"][0]["state"] = "answered"
        sent = threads.enqueue("ORCH", f"{NOTE_HEAD['ci-watch']}: - T5 is red", by_orch=True, auto=True, event=True,
                               orch_kind="ci-watch")
        self.assertEqual(sent["state"], "queued", "an idle main run does not start on a thread the intake run holds")
        self.assertEqual(self.started, [])
        intake.finish(intake.run_id(), [m for m in store.state["messages"] if m.get("lane") == "intake"],
                      "DONE: T5 rerun asked", 0.1, "", False)
        self.assertEqual(self.started, [later["id"]], "the lane is free again: the main lane goes on with T5")

    def test_setting_keeps_board_notes_in_the_main_lane(self):
        saved = config.setting
        config.setting = lambda name, default=None: False if name == "orch_intake_board" else saved(name, default)
        self.busy()
        ev = self.note("events", "T5")
        self.assertFalse(intake.tick())
        self.assertEqual(ev["state"], "queued")

    def test_a_settling_user_message_takes_the_board_notes_along(self):
        self.busy()
        ev = self.note("events", "T5", age=40)
        user = self.queue("and make a docs thread", age=1)
        self.assertFalse(intake.tick(), "the user's correction window holds them both")
        with store.lock:
            user["at"] = ago(30)
        self.assertTrue(intake.tick())
        self.assertEqual((ev["state"], user["state"]), ("intake", "merged"))
        self.assertIn("the user's own words:\nand make a docs thread", self.spawned[0])

    def test_events_are_sent_to_a_busy_orchestrator_when_its_intake_lane_is_free(self):
        self.busy()
        from board import events
        with store.lock:
            events.events_box()["pending"] = [{"at": time.time() - 3600, "level": "info", "thread": "T6",
                                               "decision": "answered", "line": "T6 finished"}]
        offered = []
        intake.offer = lambda *, immediate=False: offered.append(immediate)
        self.assertTrue(orch.flush_events())
        ev = next(m for m in store.state["messages"] if m.get("orch_kind") == "events")
        self.assertEqual((ev["state"], ev["about"]), ("queued", ["T6"]))
        self.assertEqual(offered, [True])
        self.assertTrue(intake.tick())
        self.assertEqual(ev["state"], "intake")
        with store.lock:
            events.events_box()["pending"] = [{"at": time.time() - 3600, "level": "info", "thread": "T7",
                                               "decision": "answered", "line": "T7 finished"}]
        self.assertIsNone(orch.flush_events(), "the intake lane is taken: events merge for later, as before")


class BusyDayReplay(Base):
    """The wait from a board note to the orchestrator's answer on a busy day, replayed through the real lane code
    (tests/fixtures/orch_lanes/busy_day.json): before, with board notes in the main lane only, and now."""

    def replay(self, lanes: bool) -> list[float]:
        saved = config.setting
        config.setting = lambda name, default=None: (lanes if name == "orch_intake_board" else saved(name, default))
        with store.lock:
            for n in REPLAY["notes"] + REPLAY["main"]:
                for k in [x for x in n["text"].split() if x.startswith("T")] if "text" in n else [n["thread"]]:
                    k = k.split("'")[0]
                    store.state["threads"].setdefault(k, {"id": k, "title": k, "status": "running"})
        clock = {"t": 0.0}
        main = {"msg": None, "end": None}
        lane = {"end": None}
        arrived, answered, length = {}, {}, {}

        def start_main(tid, m):
            m.update(state="running")
            store.procs["ORCH"] = FakeProc(1111)
            store.state["threads"]["ORCH"]["run"] = "running"
            main.update(msg=m, end=clock["t"] + length[m["id"]])

        def lane_started():
            if intake.running() and lane["end"] is None:
                lane["end"] = clock["t"] + REPLAY["intake_s"]

        runs.start_run = start_main
        todo = sorted([(n["at"], "main", i, n) for i, n in enumerate(REPLAY["main"])] +
                      [(n["at"], "note", i, n) for i, n in enumerate(REPLAY["notes"])], key=lambda x: x[0])
        while todo or main["end"] is not None or lane["end"] is not None:
            nxt = min([x for x in (todo[0][0] if todo else None, main["end"], lane["end"]) if x is not None])
            clock["t"] = nxt
            if main["end"] == nxt:
                m = main["msg"]
                with store.lock:
                    m.update(state="answered")
                    intake.settle_merged(m)
                    for x in intake.members(m):
                        answered[x["id"]] = nxt
                    store.procs.pop("ORCH", None)
                    store.state["threads"]["ORCH"]["run"] = "idle"
                    main.update(msg=None, end=None)
                    nxt_msg = runs._next_queued("ORCH")
                if nxt_msg:
                    with store.lock:
                        intake.merge_queued(nxt_msg)
                    start_main("ORCH", nxt_msg)
            elif lane["end"] == nxt:
                cur = intake.running()
                msgs = [m for m in store.state["messages"] if m.get("id") in cur["msgs"]]
                for m in msgs:
                    answered[m["id"]] = nxt
                lane["end"] = None
                intake.finish(cur["run"], msgs, "DONE: acted on each item", 0.1, "", False)
            else:
                _, what, _i, n = todo.pop(0)
                if what == "main":
                    m = self.queue(n["text"], age=0)
                    length[m["id"]] = n["s"]
                else:
                    m = self.queue(f"{NOTE_HEAD[n['kind']]}: - {n['thread']} needs attention", age=0, by_orch=True,
                                   event=True, auto=True, orch_kind=n["kind"])
                    length[m["id"]] = REPLAY["board_turn_s"]
                    arrived[m["id"]] = nxt
                with store.lock:
                    idle = main["msg"] is None and not intake.claimed(m)
                if idle:
                    start_main("ORCH", m)
            intake.tick()
            lane_started()
        return sorted(answered[k] - arrived[k] for k in arrived)

    @staticmethod
    def median(xs):
        n = len(xs)
        return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2

    def test_median_wait_from_board_note_to_answer_is_under_two_minutes(self):
        before = self.replay(lanes=False)
        self.tearDown()                  # a clean board for the second replay, with the same stand-ins
        self.setUp()
        after = self.replay(lanes=True)
        self.assertEqual(len(before), len(REPLAY["notes"]))
        self.assertEqual(len(after), len(REPLAY["notes"]))
        print(f"\nbusy-day replay, {len(after)} board notes: median wait before {self.median(before):.0f} s, "
              f"after {self.median(after):.0f} s (max {max(before):.0f} s -> {max(after):.0f} s)")
        self.assertGreater(self.median(before), 600, "before: board notes waited for the main run's long turns")
        self.assertLess(self.median(after), 120)
        self.assertTrue(self.decisions("intake"), "the parallel lane ran")


class RealArgs(unittest.TestCase):
    """agents.claude_args with fork_from: the real command line."""

    def test_fork_flags_once_and_the_rest_unchanged(self):
        with store.lock:
            store.state["threads"] = {}
        threads.ensure_orch()
        t = dict(store.state["threads"]["ORCH"], cwd=str(TMP), ccid="never-used")
        plain = agents.claude_args("ORCH", dict(t, ccid=""), "x", "r1", resume=False)
        fork = agents.claude_args("ORCH", t, "x", "r2", resume=False, fork_from=MAIN_SID)
        self.assertEqual(fork.count("--resume"), 1)
        self.assertEqual(fork[fork.index("--resume") + 1:fork.index("--resume") + 3], [MAIN_SID, "--fork-session"])
        self.assertNotIn("never-used", fork)
        for flag in ("--model", "--effort", "--permission-mode", "--allowedTools", "--disallowedTools"):
            self.assertEqual(fork[fork.index(flag) + 1], plain[plain.index(flag) + 1], flag)
        self.assertNotIn("--fork-session", plain)


if __name__ == "__main__":
    unittest.main()
