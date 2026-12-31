"""Thread status after a run, probe and review routing, option parsing and thread settings, with fake runs only.
Run:  python -I tests\\test_status_and_routing.py
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-status-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import (agents, config, decider, decisions, events, orch, prompts, runs, status, store, summaries, textrules,
                   threads, web)
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"

ANSWER = ("Fixed the parser.\nDONE: fixed the parser bug\nLEFT: wire it into the CLI\nNEEDS YOU: pick one\n"
          "GOAL REACHED: no\nCHECKPOINT: none\nOPTION: wire it | Wire it into the CLI")
DONE_ANSWER = "Done, tests pass.\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: quality"
ASK = "DECISION: ask-user\nREASON: authority rule 2: the user picks between the two designs\nASK USER: Which design?"


def wait_for(cond, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


class Base(unittest.TestCase):
    def setUp(self):
        wait_for(lambda: not decisions._engine_busy, secs=2.0)
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.flush()  # checkpoint the scenario reset after earlier decision threads settle
        store.procs.clear()
        decisions._engine_busy.clear()
        with store._dec_lock:
            store.DECISIONS_LOG.unlink(missing_ok=True)
        self.started, self.engine_calls, self.reply = [], [], ASK
        runs.start_run = lambda tid, msg: self.started.append(msg)
        summaries.summarize = lambda msg: None
        decider.ENGINE = self.fake_engine
        config.SLEEP = lambda s: None
        for tid in ("T1", "ORCH"):
            self.thread(tid)

    def thread(self, tid, **kw):
        store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "make the parser work", "cwd": str(TMP),
                                   "driver": "board", "status": "working", "run": "running", "options": [], "needs": "",
                                   **kw}
        return store.state["threads"][tid]

    def fake_engine(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return self.reply, {"secs": 0.1}

    def msg(self, tid="T1", state="answered", answer=ANSWER, **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": tid, "text": "go", "at": store.now(), "state": state,
             "answer": answer if state == "answered" else None, **kw}
        store.state["messages"].append(m)
        return m

    def finish(self, tid, answer=ANSWER, **kw):
        """A run of tid ends with answer, through the real read_run (fake log, dead pid)."""
        m = self.msg(tid, state="running", **kw)
        log = TMP / f"{tid}-{m['id']}.jsonl"
        log.write_text(json.dumps({"type": "result", "result": answer, "total_cost_usd": 0.1}) + "\n", encoding="utf-8")
        store.procs[tid] = object()
        runs.read_run(tid, m, 999_999, log)
        return m


class StaleAnswers(Base):
    """B1 (b): a decision or summary for an answer that is no longer the latest never changes status."""

    def test_is_latest(self):
        old = self.msg()
        self.assertTrue(status.is_latest("T1", old))
        new = self.msg(state="running")
        self.assertFalse(status.is_latest("T1", old))
        self.assertTrue(status.is_latest("T1", new))
        new["state"] = "deleted"
        self.assertTrue(status.is_latest("T1", old))
        self.msg(state="answered", review="quality")        # a review runs in a thread of its own: not a newer turn
        self.assertTrue(status.is_latest("T1", old))
        store.procs["T1"] = object()
        self.assertFalse(status.is_latest("T1", old))

    def test_late_summary_for_older_answer_keeps_working(self):
        t = store.state["threads"]["T1"]
        old = self.msg(answer="Done.\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes",
                       summary="Decision for you: should I also change the download type?")
        t.update(complete=True, run="idle", status="working")    # the next run is just starting
        self.msg(state="running")
        summaries.uncomplete_if_open(old)
        self.assertEqual(t["status"], "working")
        self.assertTrue(t["complete"])                           # the newer run's own result decides

    def test_late_engine_failure_for_older_answer_keeps_working(self):
        t = store.state["threads"]["T1"]
        old = self.msg()
        self.msg(state="answered")                                # a newer turn already answered and is being decided
        t.update(run="idle", status="working", deciding=True, needs="the orchestrator is deciding this…")
        decisions.engine_gave_up("T1", t, old, "boom", {}, 3)
        self.assertEqual(t["status"], "working")
        self.assertEqual(t["needs"], "the orchestrator is deciding this…")

    def test_late_decision_for_older_answer_keeps_working(self):
        t = store.state["threads"]["T1"]
        old = self.msg()
        t.update(run="idle", status="working")
        req_at = store.now()
        self.msg(state="queued", by_orch=True)                    # something newer is already queued
        decisions.apply_decision("T1", t, old, textrules.parse_summary(ANSWER), textrules.parse_decision(ASK), req_at)
        self.assertEqual(t["status"], "working")


class SummaryHold(Base):
    """B17: after a run the thread stays working until its summary is written and a decision exists."""

    def hold_summary(self):
        release = threading.Event()
        self.addCleanup(release.set)
        summaries.summarize = lambda msg: release.wait()
        return release

    def test_no_engine_waits_for_summary(self):
        release = self.hold_summary()
        msg = self.finish("ORCH")
        t = store.state["threads"]["ORCH"]
        self.assertEqual(t["status"], "working")
        self.assertEqual(t.get("needAfterSummary"), msg["id"])
        release.set()
        self.assertTrue(wait_for(lambda: t["status"] == "need", secs=30))
        self.assertNotIn("needAfterSummary", t)

    def test_decision_before_summary(self):
        release = self.hold_summary()
        msg = self.finish("T1")
        t = store.state["threads"]["T1"]
        self.assertTrue(wait_for(lambda: not t.get("deciding") and t.get("lastDecision"), secs=30))
        self.assertEqual(t["lastDecision"]["kind"], "ask-user")
        self.assertEqual(t["status"], "working")                  # decided, but the summary isn't written yet
        self.assertEqual(t.get("needAfterSummary"), msg["id"])
        release.set()
        self.assertTrue(wait_for(lambda: t["status"] == "need", secs=30))

    def test_summary_before_decision(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def held_decision(prompt, cwd):
            release.wait()
            return self.fake_engine(prompt, cwd)

        decider.ENGINE = held_decision
        msg = self.finish("T1")
        t = store.state["threads"]["T1"]
        self.assertTrue(wait_for(lambda: not msg.get("summarizing"), secs=30))
        self.assertEqual(t["status"], "working")                  # summary done, the engine still deciding
        self.assertTrue(t.get("deciding"))
        release.set()
        self.assertTrue(wait_for(lambda: t["status"] == "need", secs=30))

    def test_stopped_run_needs_you_at_once(self):
        m = self.msg("T1", state="running")
        m["state"] = "stopped"
        log = TMP / "stopped.jsonl"
        log.write_text("", encoding="utf-8")
        runs.read_run("T1", m, 999_999, log)
        self.assertEqual(store.state["threads"]["T1"]["status"], "need")


PARK = ("DECISION: park\nREASON: the paid run was put off by the user and nothing else is left\n"
        "WAITS FOR: your go-ahead for the paid run\nOPTION: Run it now | Run the paid run once and report")
PUT_OFF = ("Built and tested.\nDONE: parser built and tested\nLEFT: the paid run, deferred by you\nNEEDS YOU: nothing\n"
           "GOAL REACHED: yes\nCHECKPOINT: none\nOPTION: run it | Run the paid run")
FINISHED = "Built and tested.\nDONE: parser built and tested\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none"


class Parked(Base):
    """Not finished, and nothing is needed from the user: the thread waits outside "needs you", with no question and no
    "accept as done", until a run or the user moves it."""

    def setUp(self):
        super().setUp()
        self._answered = orch.user_answered
        orch.user_answered = lambda tid, text: None

    def tearDown(self):
        orch.user_answered = self._answered

    def settle(self, kind):
        t = store.state["threads"]["T1"]
        # the decision runs a real engine process; a loaded Windows runner needs far longer than 5 s to start one
        self.assertTrue(wait_for(lambda: not t.get("deciding") and (t.get("lastDecision") or {}).get("kind") == kind
                                 and t["status"] == "need", secs=60))
        return t

    def park(self):
        self.reply = PARK
        self.finish("T1", answer=PUT_OFF)
        return self.settle("park")

    def test_a_parked_thread_asks_nothing_and_is_not_complete(self):
        t = self.park()
        self.assertEqual(t["parked"]["note"], "your go-ahead for the paid run")
        self.assertEqual(t["needs"], "Not finished: your go-ahead for the paid run. Start it with a button, or move it to "
                                     "done if that is enough.")   # no waiting state: in needs you
        self.assertFalse(t.get("complete"))
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]], [("Run it now", False)])
        self.assertEqual(self.started, [])                      # nothing was sent to the thread
        self.assertIn("NOT FINISHED (left: the paid run, deferred by you)", self.engine_calls[0])

    def test_orch_hears_it_as_an_overview_not_as_a_question(self):
        self.park()
        mine = [e for e in events.events_box()["pending"] if e["thread"] == "T1"]
        self.assertEqual([(e["decision"], e["level"]) for e in mine], [("park", "soon")])

    def test_the_next_run_takes_the_mark_off(self):
        t = self.park()
        self.reply = ASK
        self.finish("T1")
        self.settle("ask-user")
        self.assertNotIn("parked", t)
        self.assertEqual(t["needs"], "Which design?")

    def test_a_later_finished_answer_can_be_accepted(self):
        t = self.park()
        self.reply = "DECISION: complete\nREASON: the paid run passed and nothing is left (checked the run log)"
        self.finish("T1", answer=FINISHED)
        self.settle("complete")
        self.assertNotIn("parked", t)
        self.assertTrue(t["complete"])
        self.assertIn("accept as done", t["needs"])

    def test_closing_or_reopening_by_hand_takes_the_mark_off(self):
        t = self.park()
        self.assertEqual(post("/api/status", {"thread": "T1", "status": "done", "by": "you"})[0], 200)
        self.assertNotIn("parked", t)
        self.assertEqual(t["status"], "done")

    def test_engine_complete_for_an_unfinished_answer_is_parked_too(self):
        self.reply = "DECISION: complete\nREASON: the goal is met; the paid run stays deferred by the user"
        self.finish("T1", answer=PUT_OFF)
        t = self.settle("park")
        self.assertFalse(t.get("complete"))
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])
        self.assertEqual(t["parked"]["note"], "the paid run, deferred by you")
        self.assertEqual(t["options"][0]["label"], "run it")       # its own buttons stay on the row
        self.assertFalse(any(o.get("rec") for o in t["options"]), "nothing is recommended on a parked thread")


class ProbeAndReviewRouting(Base):
    """B4 / B16: once reviewDone or probeDone is set, the thread's runs go to the decision engine."""

    def test_finished_review_thread_hands_its_findings_on(self):
        """A review thread that already handed back and answers again is not decided: what it found goes to the
        reviewed thread to fix, and the review thread closes (11 Dec: it used to wait in "needs you")."""
        self.thread("T2", kind="review", reviewDone=True, reviewOf="T1", reviewKind="quality")
        self.finish("T2", answer="Looked again.\nVERDICT: concerns\nMUST FIX: the fallback is missing\nNEEDS YOU: nothing")
        self.assertTrue(wait_for(lambda: any(m["thread"] == "T1" for m in self.started)))
        self.assertIn("the fallback is missing", next(m for m in self.started if m["thread"] == "T1")["text"])
        self.assertEqual(store.state["threads"]["T2"]["status"], "done")
        self.assertEqual(self.engine_calls, [])

    def test_finished_probe_is_decided(self):
        self.thread("T2", kind="probe", probeDone=True, spawned_by="T1", mode="plan")
        self.finish("T2")
        self.assertTrue(wait_for(lambda: self.engine_calls))

    def test_open_review_still_hands_back_without_engine(self):
        self.thread("T2", kind="review", reviewOf="T1", reviewKind="quality")
        self.finish("T2", answer="VERDICT: pass\nMUST FIX: nothing", review="quality")
        time.sleep(0.3)
        self.assertEqual(self.engine_calls, [])
        self.assertTrue(store.state["threads"]["T2"]["reviewDone"])


class FirstTask(Base):
    """B12: a review thread's task is its review request."""

    def test_review_thread(self):
        self.thread("T2", kind="review")
        self.msg("T2", text="Independent quality review of T1", review="quality")
        self.msg("T2", text="Orchestrator (from T1): something else")
        self.assertEqual(status.first_task("T2"), "Independent quality review of T1")

    def test_work_thread_skips_review_runs(self):
        self.msg("T1", text="Independent quality review (10:00)", review="quality")
        self.msg("T1", text="Build the parser")
        self.assertEqual(status.first_task("T1"), "Build the parser")


class Options(Base):
    """B6: no agent option is dropped for review buttons. B10: none / nothing / n/a / empty are no buttons."""

    def test_all_agent_options_then_reviews(self):
        ans = ("Ready.\nDONE: x\nLEFT: nothing\nNEEDS YOU: commit, ignore or leave BUGS.md\nGOAL REACHED: no\n"
               "CHECKPOINT: release\nOPTION: commit | Commit BUGS.md as is\nOPTION: ignore | Ignore BUGS.md\n"
               "OPTION: leave it | Leave BUGS.md untracked")
        self.finish("ORCH", answer=ans)
        opts = store.state["threads"]["ORCH"]["options"]
        self.assertEqual([o["label"] for o in opts[:3]], ["commit", "ignore", "leave it"])
        self.assertTrue(opts[3:] and all(o.get("review") for o in opts[3:]))

    def test_review_verdict_keeps_every_earlier_option(self):
        t = store.state["threads"]["ORCH"]
        t["options"] = [{"label": ln, "text": ln} for ln in ("a", "b", "c")]
        self.finish("ORCH", answer="VERDICT: fail\nMUST FIX: the parser crash", review="quality")
        self.assertEqual([o["label"] for o in t["options"]], ["fix the findings", "a", "b", "c"])

    def test_empty_options_dropped(self):
        for line in ("OPTION: none", "OPTION: none | none", "OPTION: Nothing.", "OPTION: n/a | n/a", "OPTION: - | -",
                     "OPTION: go | none", "OPTION: (none)", "OPTION: N/A"):
            self.assertEqual(textrules.parse_summary(line)["options"], [], line)
            self.assertEqual(textrules.parse_decision(line)["options"], [], line)
        self.assertEqual([o["label"] for o in textrules.parse_summary("OPTION: none of these | Pick another way")["options"]],
                         ["none of these"])


class OneAcceptButton(Base):
    """11 Dec: a complete thread carried the agent's own "Accept as done" option next to the board's own button."""

    def test_complete_drops_close_only_options(self):
        t = store.state["threads"]["T1"]
        t["options"] = [{"label": "Accept as done", "text": "The work is done: close this thread."},
                        {"label": "Push the fix", "text": "Push it"}]
        m = self.msg(answer=DONE_ANSWER)
        decisions.apply_decision("T1", t, m, textrules.parse_summary(DONE_ANSWER),
                                 textrules.parse_decision("DECISION: complete\nREASON: goal reached"), store.now())
        self.assertTrue(t["complete"])
        labels = [o["label"] for o in t["options"]]
        self.assertNotIn("Accept as done", labels)
        self.assertIn("Push the fix", labels)

    def test_complete_rejected_for_skipped_live_trial_even_after_prior_nudge(self):
        t = store.state["threads"]["T1"]
        answer = DONE_ANSWER + "\nNeither merging nor a live queue trial was required, so the ownership refusal requires no further work here."
        m = self.msg(answer=answer)
        store.log_decision({"thread": "T1", "decision": "continue", "unparked": True})
        decisions.apply_decision("T1", t, m, textrules.parse_summary(answer),
                                 textrules.parse_decision("DECISION: complete\nREASON: goal reached"), store.now())
        self.assertFalse(t.get("complete", False))
        self.assertEqual(t["lastDecision"]["kind"], "continue")
        self.assertIn("Execute the live end-to-end verification", store.state["messages"][-1]["text"])

    def check_verification_continues(self, admission):
        t = store.state["threads"]["T1"]
        answer = DONE_ANSWER + "\n" + admission
        m = self.msg(answer=answer)
        decisions.apply_decision("T1", t, m, textrules.parse_summary(answer),
                                 textrules.parse_decision("DECISION: complete\nREASON: goal reached"), store.now())
        self.assertFalse(t.get("complete", False))
        self.assertEqual(t["lastDecision"]["kind"], "continue")
        self.assertIn("SQLite database", store.state["messages"][-1]["text"])

    def test_never_ran_live_trial_requires_continuation(self):
        self.check_verification_continues("I never ran the live queue trial.")

    def test_exclusively_mocked_checks_require_continuation(self):
        self.check_verification_continues("I tested exclusively with mocks.")

    def test_complete_rejected_for_only_fake_request_tests(self):
        self.check_verification_continues("The new tests only use FakeRequest and stubbed handlers.")

    def test_late_summary_with_missing_trial_withdraws_complete_and_continues(self):
        t = store.state["threads"]["T1"]
        m = self.msg(answer=DONE_ANSWER, summary="Live queue trial was skipped.")
        t.update(complete=True, run="idle", status="need")
        summaries.uncomplete_if_open(m)
        self.assertFalse(t["complete"])
        self.assertIn("Run the live behavioral verification", store.state["messages"][-1]["text"])

    def test_close_label(self):
        for lb in ("Accept as done", "close thread", "Move to done.", "Mark as done"):
            self.assertTrue(status.close_label({"label": lb}), lb)
        for lb in ("check quality", "Accept as done and merge", "Close the PR"):
            self.assertFalse(status.close_label({"label": lb}), lb)
        self.assertEqual(status.without_close([{"label": "Done"}, {"label": "go"}]), [{"label": "go"}])


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def _opts(path, body, token=True):
    return locals()          # the old FakeRequest signature, kept so every call site reads the same


def post(path, body, *_a, **_kw):
    o = _opts(path, body, *_a, **_kw)
    cookie = o.get("cookie", o.get("signed", o.get("user", o.get("token", True))))
    agent = o.get("agent", "")
    body = {"via": "typed", **body}
    return _post(path, body, cookie=bool(cookie), agent=agent)


class ProbeChanges(Base):
    """B14: a read-only probe asked to change files offers a work thread instead of permission walls."""

    def setUp(self):
        super().setUp()
        self.p = self.thread("T2", kind="probe", probeDone=True, spawned_by="T1", mode="plan", run="idle", status="need")
        self.msg("T2", answer="RESULT: the fallback is missing\nEVIDENCE: runner.py:40\nCONFIDENCE: high")

    def test_change_request_is_held_with_work_thread_button(self):
        code, out = post("/api/send", {"thread": "T2", "text": "Implement the fallback in runner.py", "by": "you"})
        self.assertEqual((code, out.get("held")), (200, True))
        self.assertEqual(self.started, [])
        self.assertEqual(self.p["options"][0]["label"], "make a work thread for this")
        self.assertEqual(self.p["options"][1]["text"], "Read-only: Implement the fallback in runner.py")

    def test_questions_still_run(self):
        code, _out = post("/api/send", {"thread": "T2", "text": "Which file holds the fallback?", "by": "you"})
        self.assertEqual(code, 200)
        self.assertEqual(len(self.started), 1)

    def test_scratch_probe_may_change_files(self):
        self.p["probeScratch"] = True
        post("/api/send", {"thread": "T2", "text": "Fix the test script", "by": "you"})
        self.assertEqual(len(self.started), 1)

    def test_button_makes_a_work_thread(self):
        code, out = post("/api/send", {"thread": "T2", "text": "Make a work thread for this: Implement the fallback"})
        self.assertEqual(code, 200)
        new = store.state["threads"][out["thread"]]
        self.assertNotEqual(new.get("kind"), "probe")
        self.assertEqual(new["cwd"], self.p["cwd"])
        self.assertIn("Implement the fallback", self.started[-1]["text"])
        self.assertIn("the fallback is missing", self.started[-1]["text"])
        self.assertEqual((self.p["status"], self.p["movedTo"]), ("done", out["thread"]))

    def test_only_the_user_makes_a_work_thread(self):
        code, _ = post("/api/send", {"thread": "T2", "text": "Make a work thread for this: Implement it"}, token=False)
        self.assertEqual(code, 403)

    def test_permission_wall_offers_work_thread_first(self):
        self.p.update(run="running", status="working")
        self.finish("T2", answer="I can't, plan mode blocks edits.\nDONE: nothing\nLEFT: the change\n"
                                 "NEEDS YOU: turn off plan mode\nGOAL REACHED: no\nCHECKPOINT: none\n"
                                 "OPTION: allow edits | Turn off plan mode and retry", text="Read-only: fix it")
        self.assertEqual(self.p["options"][0]["label"], "make a work thread for this")
        self.assertEqual(self.p["options"][1]["label"], "allow edits")


class Settings(Base):
    """B15: thread settings change only through the board, by the user."""

    def test_endpoint_needs_the_signed_in_page(self):
        self.assertTrue(web.needs_user("/api/settings", {}))
        self.assertEqual(post("/api/settings", {"thread": "T1", "mode": "acceptEdits"}, token=False)[0], 403)
        code, out = post("/api/settings", {"thread": "T1", "mode": "acceptEdits", "allow": "Bash(npm test:*)"})
        self.assertEqual(code, 200)
        self.assertEqual((out["mode"], out["allowed"]), ("acceptEdits", ["Bash(npm test:*)"]))
        self.assertEqual(post("/api/settings", {"thread": "T1", "revoke": "Bash(npm test:*)"})[1]["allowed"], [])

    def test_bad_values_change_nothing(self):
        t = store.state["threads"]["T1"]
        t["mode"] = "default"
        self.assertTrue(threads.apply_settings("T1", mode="bypassPermissions"))
        self.assertTrue(threads.apply_settings("T1", mode="plan", allow="Edit,Write"))
        self.assertEqual((t["mode"], t.get("allowed", [])), ("default", []))
        self.assertTrue(threads.apply_settings("ORCH", mode="auto"))
        self.thread("T2", kind="probe", mode="plan")
        self.assertIn("work thread", threads.apply_settings("T2", mode="acceptEdits"))

    def test_button_from_an_agent_option(self):
        t = store.state["threads"]["T1"]
        t.update(run="idle", mode="default")
        self.assertTrue(web.needs_token("/api/send", {"text": "Board settings: mode acceptEdits"}))
        self.assertEqual(post("/api/send", {"thread": "T1", "text": "Board settings: mode acceptEdits"}, token=False)[0], 403)
        code, _ = post("/api/send", {"thread": "T1", "text": "Board settings: mode acceptEdits", "by": "you"})
        self.assertEqual(code, 200)
        self.assertEqual(t["mode"], "acceptEdits")
        self.assertIn("Retry what was blocked", self.started[-1]["text"])

    def test_agents_are_told(self):
        self.assertIn("never edit the board's data/state.json, never restart the board", prompts.RULES)
        self.assertIn("Board settings: mode acceptEdits", prompts.RULES)

    def test_closed_thread_with_old_queued_notice_is_done_but_running_work_still_counts(self):
        closed = {"id": "T985", "driver": "board", "status": "done", "run": "idle", "updated": store.now()}
        notice = [{"id": "old", "thread": "T985", "state": "queued", "principal": "board", "text": "old notice", "at": store.now()}]
        self.assertEqual(status.board_tab(closed, notice, []), "done")
        self.assertEqual(status.board_tab(dict(closed, run="running"), notice, []), "working")
        self.assertEqual(status.board_tab(dict(closed, status="need"), notice, []), "working")
        waiting = [{"id": "p1", "thread": "T985", "state": "waiting"}]
        self.assertEqual(status.board_tab(closed, notice, waiting), "need")

    def test_cloud_blocked_queued_thread_is_not_working_or_busy(self):
        from board import cloudturns, payload
        t = {
            "id": "T984", "title": "Review", "driver": "board", "status": "need", "run": "idle",
            "cloud": True, "engine": "codex", "needs": cloudturns.WAIT, "updated": store.now(),
        }
        msgs = [{"id": "m1", "thread": "T984", "state": "queued", "text": "continue", "at": store.now()}]
        self.assertTrue(status.cloud_blocked(t))
        self.assertEqual(status.board_tab(t, msgs, []), "need")
        with store.lock:
            store.state["threads"]["T984"] = t
            store.state["messages"] = list(msgs)
            state = payload.page_state(store.state, only_tid="T984")
        self.assertEqual(state["threads"]["T984"]["tab"], "need")
        self.assertEqual(state["threads"]["T984"]["effective"]["state"], "needs")
        self.assertNotEqual(state["threads"]["T984"]["effective"]["kind"], "activity")
        js_path = HERE / "static" / "board.js"
        node = __import__("shutil").which("node")
        if node:
            script = (
                "const fs = require('fs');\n"
                f"const src = fs.readFileSync({json.dumps(str(js_path))}, 'utf8');\n"
                "const cb = src.match(/const cloudBlocked=[^\\n]+/)[0];\n"
                "const bz = src.match(/const busy=[^\\n]+/)[0];\n"
                f"const S = {{messages: {json.dumps(msgs)}}};\n"
                "const waitingPerms=()=>[], deciding=()=>false, summarizing=()=>false, onHold=()=>false;\n"
                "const t = " + json.dumps(t) + ";\n"
                "const fn = new Function('S','waitingPerms','deciding','summarizing','onHold','t', cb + '\\n' + bz + '\\nreturn {blocked: cloudBlocked(t), busy: busy(t)};');\n"
                "console.log(JSON.stringify(fn(S,waitingPerms,deciding,summarizing,onHold,t)));\n"
            )
            out = json.loads(__import__("subprocess").check_output([node, "-e", script], text=True))
            self.assertEqual(out, {"blocked": True, "busy": False})


if __name__ == "__main__":
    unittest.main(verbosity=1)
