"""A thread that waits on something the board can check (board/waits.py): another thread's result, a pull request's
merge or checks, a CI run. The board wakes it itself once, with what happened, or with the fact that it can no
longer happen; a next step that is the user's becomes one question then. The decision engine sets such a wait with a
park's WAIT ON line, the orchestrator with POST /api/threads/wait.
Run:  python -I tests\\test_waits.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-waits-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import (agents, config, decider, decisions, events, orch, runs, startwhen, store, summaries, textrules,
                   waits, web)
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"
ORCH_PROMPT = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")

# T137's answer on 11 Dec, and the engine's park on T154
T137_REPLY = ("Fixtures are ready.\nDONE: phase 2 fixtures built and tested\nLEFT: the first green ephemeral run (thread "
              "T154) must finish; then the PR #414 merge can go ahead\nNEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none")
PARK_ON_T154 = ("DECISION: park\nREASON: it waits for T154's first green ephemeral run\nWAITS FOR: T154's first green "
                "ephemeral run\nPUT OFF: outside\nWAIT ON: T154 finished\nMESSAGE: Check the run's result, then finish "
                "the remaining fixtures and report.")


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class FakeRequest(web.H):
    def _browser(self):
        return True

    def __init__(self, path, body, cookie=True, agent=""):
        raw = json.dumps({"via": "typed", **body}).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _agent_refused(self, who, what):
        pass

    def _json(self, code, obj):
        self.out = (code, obj)


def call(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


def orch_call(path, body):
    return call(path, body, cookie=False, agent="ORCH")


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.started, self.prs, self.runs = [], {}, {}
        self.reply = PARK_ON_T154
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg["text"]))),
                                (summaries, "summarize", lambda msg: None),
                                (store, "save_and_push", lambda *a, **k: None),
                                (decider, "ENGINE", lambda prompt, cwd: (self.reply, {"secs": 0.1})),
                                (startwhen, "pr_info", lambda pr: self.prs.get(pr)),
                                (startwhen, "run_info", lambda run: self.runs.get(run)),
                                (startwhen, "PR_BACKGROUND", False)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        for tid in ("T137", "T154", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "g", "cwd": str(TMP),
                                           "driver": "board", "status": "need", "run": "idle", "options": [],
                                           "needs": "", "done": ""}

    def wait(self, until, then="Merge-free next step: finish the fixtures and report.", **kw):
        code, out = orch_call("/api/threads/wait", {"thread": "T137", "until": until, "then": then, **kw})
        self.assertEqual(code, 200, out)
        return out

    def kinds(self, tid="T137"):
        return [d["decision"] for d in store.recent_decisions(tid, n=999)]

    def woke(self, tid="T137"):
        return [text for t, text in self.started if t == tid]

    def assert_woken_once(self, *parts):
        self.assertEqual(len(self.woke()), 1, self.started)
        for p in parts:
            self.assertIn(p, self.woke()[0])
        self.assertNotIn("waitFor", store.state["threads"]["T137"])
        self.assertEqual(self.kinds().count("wait-woke"), 1)
        for _ in range(3):
            waits.due(time.time() + 10_000)
        self.assertEqual(len(self.woke()), 1)


class Waiting(Base):
    def test_a_waiting_thread_counts_as_working_and_asks_nobody(self):
        out = self.wait([{"thread": "T154", "is": "goal_reached"}], why="T154's first green run")
        self.assertEqual(out["waiting"], "T154 reports its goal reached")
        t = store.state["threads"]["T137"]
        self.assertEqual(t["needs"], "")
        self.assertNotIn("T137", [x[0] for x in decisions.waiting_threads()])
        self.assertIn("it waits until T154 reports its goal reached", orch.thread_now("T137"))
        waits.due()
        self.assertEqual(self.started, [])
        self.assertIn("wait-set", self.kinds())

    def test_the_review_round_leaves_it_alone(self):
        from board import rounds
        self.wait([{"thread": "T154"}])
        t = store.state["threads"]["T137"]
        t["updated"] = stamp(3600)
        self.assertIsNone(rounds.thread_items("T137", t, time.time()))

    def test_agents_other_than_the_orchestrator_are_refused(self):
        code, _ = call("/api/threads/wait", {"thread": "T137", "until": [{"thread": "T154"}]}, cookie=False,
                       agent="T154")
        self.assertEqual(code, 403)
        self.assertNotIn("waitFor", store.state["threads"]["T137"])

    def test_bad_conditions_are_refused(self):
        for bad in ([], [{"pr": "x"}], [{"run": "nope"}], [{"thread": "T137"}], [{"thread": "T154", "is": "soon"}]):
            self.assertEqual(orch_call("/api/threads/wait", {"thread": "T137", "until": bad})[0], 400, bad)

    def test_writing_to_it_ends_the_wait(self):
        self.wait([{"thread": "T154"}])
        call("/api/send", {"thread": "T137", "text": "go on without T154"})
        self.assertNotIn("waitFor", store.state["threads"]["T137"])
        self.assertIn("wait-ended", self.kinds())

    def test_cancel(self):
        self.wait([{"thread": "T154"}])
        self.assertEqual(orch_call("/api/threads/wait", {"thread": "T137", "cancel": True}),
                         (200, {"ok": True, "cancelled": True}))
        store.state["threads"]["T154"]["status"] = "done"
        waits.due()
        self.assertEqual(self.started, [])

    def test_a_held_thread_is_not_woken(self):
        self.wait([{"thread": "T154"}])
        call("/api/threads/hold", {"thread": "T137", "why": "mine"})
        store.state["threads"]["T154"]["status"] = "done"
        waits.due()
        self.assertEqual(self.started, [])
        self.assertIn("waitFor", store.state["threads"]["T137"])

    def test_the_orchestrator_is_told_how(self):
        for part in ("/api/threads/wait", '"until"', '"is": "green"', '{"run": "owner/repo/<run id>"}', '"cancel": true'):
            self.assertIn(part, ORCH_PROMPT)


class Wakes(Base):
    def test_wake_on_thread_done_with_its_result(self):
        self.wait([{"thread": "T154", "is": "goal_reached"}])
        store.state["threads"]["T154"].update(claimsDone=True, done="first green ephemeral run: 42 passed")
        waits.due()
        self.assert_woken_once("Board: what you waited for has happened: T154 reports its goal reached",
                               "first green ephemeral run: 42 passed", "Continue: Merge-free next step")

    def test_wake_on_thread_accepted_as_done(self):
        self.wait([{"thread": "T154"}])
        store.state["threads"]["T154"]["claimsDone"] = True     # a claim is not "done"
        waits.due()
        self.assertEqual(self.started, [])
        store.state["threads"]["T154"]["status"] = "done"
        waits.due()
        self.assert_woken_once("T154 is done")

    def test_wake_on_thread_answered(self):
        self.wait([{"thread": "T154", "is": "answered"}])
        store.state["messages"].append({"id": "a0", "thread": "T154", "text": "x", "at": stamp(60),
                                        "state": "answered", "answeredAt": stamp(60)})   # before the wait
        waits.due()
        self.assertEqual(self.started, [])
        store.state["messages"].append({"id": "a1", "thread": "T154", "text": "y", "at": stamp(-1),
                                        "state": "answered", "answeredAt": stamp(-2)})
        waits.due()
        self.assert_woken_once("T154 answered")

    def test_wake_on_pr_merged(self):
        self.wait([{"pr": "acme/app#414"}])
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "green"}
        now = time.time()
        waits.due(now)
        self.assertEqual(self.started, [])
        self.prs["acme/app#414"] = {"state": "MERGED", "checks": "green"}
        waits.due(now + 30)                                    # gh is asked at most every PR_EVERY seconds
        self.assertEqual(self.started, [])
        waits.due(now + startwhen.PR_EVERY + 1)
        self.assert_woken_once("PR acme/app#414 is merged")

    def test_wake_on_pr_green(self):
        self.wait([{"pr": "acme/app#414", "is": "green"}])
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "pending"}
        now = time.time()
        waits.due(now)
        self.assertEqual(self.started, [])
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "green"}
        waits.due(now + startwhen.PR_EVERY + 1)
        self.assert_woken_once("PR acme/app#414's checks are green")

    def test_wake_on_ci_run(self):
        self.wait([{"run": "https://github.com/acme/app/actions/runs/987654"}])
        self.runs["acme/app/987654"] = {"status": "IN_PROGRESS", "conclusion": ""}
        now = time.time()
        waits.due(now)
        self.assertEqual(self.started, [])
        self.runs["acme/app/987654"] = {"status": "COMPLETED", "conclusion": "SUCCESS"}
        waits.due(now + startwhen.PR_EVERY + 1)
        self.assert_woken_once("CI run acme/app/987654 succeeded")

    def test_all_must_hold(self):
        self.wait([{"thread": "T154", "is": "goal_reached"}, {"pr": "acme/app#414", "is": "green"}])
        store.state["threads"]["T154"]["claimsDone"] = True
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "pending"}
        now = time.time()
        waits.due(now)
        self.assertEqual(self.started, [])
        self.assertIn("✓", store.state["threads"]["T137"]["waitFor"]["text"])
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "green"}
        waits.due(now + startwhen.PR_EVERY + 1)
        self.assert_woken_once("T154 reports its goal reached", "checks are green")

    def test_pr_state_reads_pr_info(self):
        self.prs["acme/app#1"] = {"state": "MERGED", "checks": "green"}
        self.assertEqual(startwhen.pr_state("acme/app#1"), "MERGED")
        self.assertIsNone(startwhen.pr_state("acme/app#2"))

    def test_checks_of_gh_rollup(self):
        self.assertEqual(startwhen.checks_of([]), "pending")
        self.assertEqual(startwhen.checks_of([{"status": "COMPLETED", "conclusion": "SUCCESS"},
                                              {"state": "SUCCESS"}, {"conclusion": "SKIPPED"}]), "green")
        self.assertEqual(startwhen.checks_of([{"conclusion": "SUCCESS"}, {"status": "IN_PROGRESS"}]), "pending")
        self.assertEqual(startwhen.checks_of([{"conclusion": "FAILURE"}, {"status": "IN_PROGRESS"}]), "failed")


class CantHappen(Base):
    def assert_told(self, why):
        self.assert_woken_once("Board: what you waited for can no longer happen: " + why,
                               "what you had planned for after the wait was: Merge-free next step")

    def test_pr_closed_without_merge(self):
        self.wait([{"pr": "acme/app#414"}])
        self.prs["acme/app#414"] = {"state": "CLOSED", "checks": "green"}
        waits.due()
        self.assert_told("PR acme/app#414 was closed without a merge")

    def test_checks_failed(self):
        self.wait([{"pr": "acme/app#414", "is": "green"}])
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "failed"}
        waits.due()
        self.assert_told("PR acme/app#414 has failing checks")

    def test_ci_run_failed(self):
        self.wait([{"run": "acme/app/55"}])
        self.runs["acme/app/55"] = {"status": "COMPLETED", "conclusion": "FAILURE"}
        waits.due()
        self.assert_told("CI run acme/app/55 ended failure")

    def test_thread_discarded_or_gone(self):
        self.wait([{"thread": "T154"}])
        store.state["threads"]["T154"].update(status="done", discarded=True)
        waits.due()
        self.assert_told("T154 was discarded")
        self.started.clear()
        store.state["threads"]["T200"] = {"id": "T200", "status": "need", "driver": "board"}
        store.DECISIONS_LOG.unlink()
        self.wait([{"thread": "T200"}])
        del store.state["threads"]["T200"]
        waits.due()
        self.assert_told("T200 no longer exists")


class UsersStep(Base):
    def test_a_step_only_the_user_takes_becomes_one_question_then(self):
        self.wait([{"pr": "acme/app#414", "is": "green"}], then="Deploy it to production now.")
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "pending"}
        now = time.time()
        waits.due(now)
        t = store.state["threads"]["T137"]
        self.assertEqual(t["needs"], "")                        # never asked before it can be done
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "green"}
        waits.due(now + startwhen.PR_EVERY + 1)
        self.assertEqual(self.started, [])                      # not sent to the agent
        self.assertIn("PR acme/app#414's checks are green. Go ahead: Deploy it to production now?", t["needs"])
        self.assertEqual(t["options"][0]["label"], "go ahead")
        self.assertTrue([e for e in events.events_box()["pending"] if e["thread"] == "T137"
                         and e["decision"] == "ask-user"])
        self.assertNotIn("waitFor", t)


class Engine(Base):
    def decide(self):
        m = {"id": "m1", "thread": "T137", "text": "build the fixtures", "at": stamp(120), "state": "answered",
             "answer": T137_REPLY, "startedAt": stamp(120), "answeredAt": stamp(1), "cost": 0.1}
        store.state["messages"].append(m)
        store.state["threads"]["T137"]["deciding"] = True
        return decisions.decide_next("T137", m, textrules.parse_summary(T137_REPLY))

    def test_t137_park_on_t154_becomes_a_wait_and_wakes_itself(self):
        self.assertEqual(self.decide(), "park")
        t = store.state["threads"]["T137"]
        self.assertEqual(t["waitFor"]["conds"], [{"thread": "T154", "is": "goal_reached"}])
        self.assertEqual(t["needs"], "")
        self.assertIn("wait-set", self.kinds())
        self.assertFalse([e for e in events.events_box()["pending"] if e["thread"] == "T137"])  # nobody is asked
        store.state["threads"]["T154"].update(claimsDone=True, done="first green ephemeral run passed")
        waits.due()
        self.assert_woken_once("T154 reports its goal reached (its result: first green ephemeral run passed)",
                               "Continue: Check the run's result")

    def test_an_unreadable_wait_on_is_an_ordinary_park(self):
        self.reply = PARK_ON_T154.replace("WAIT ON: T154 finished", "WAIT ON: when the moon is full")
        self.assertEqual(self.decide(), "park")
        self.assertNotIn("waitFor", store.state["threads"]["T137"])

    def test_parse_line(self):
        self.assertEqual(waits.parse_line("T154 finished and PR acme/app#414 green; run acme/app/77"),
                         [{"thread": "T154", "is": "goal_reached"}, {"pr": "acme/app#414", "is": "green"},
                          {"run": "acme/app/77"}])
        self.assertEqual(waits.parse_line("T5 done, PR a/b#1 merged, at 2026-12-12T09:00"),
                         [{"thread": "T5", "is": "done"}, {"pr": "a/b#1"}, {"at": "2026-12-12T09:00"}])
        self.assertEqual(waits.parse_line("none"), [])
        self.assertEqual(waits.parse_line("T154 finished and the moon"), [])

    def test_the_engine_is_told_to_prefer_a_wait(self):
        prompt = (HERE / "board" / "decisions.py").read_text(encoding="utf-8")
        self.assertIn("WAIT ON:", prompt)
        self.assertIn("prefer this to a plain park", prompt)


POLL_REPLY = ("Pushed the fix; the PR's checks are still running.\nDONE: pushed, the checks of acme/app#414 are still running\n"
              "LEFT: wait for the checks, then merge\nNEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none")
POLL_CONTINUE = ("DECISION: continue\nREASON: the checks are still running\n"
                 "MESSAGE: Poll the checks of acme/app#414 again and report when they are done.")


class PollBecomesWait(Base):
    """Finding H3: "the checks are still running" is a wait on the pull request, not a poll sent to the agent."""

    def decide(self, reply=POLL_CONTINUE, answer=POLL_REPLY):
        self.reply = reply
        m = {"id": "m1", "thread": "T137", "text": "fix it", "at": stamp(120), "state": "answered",
             "answer": answer, "startedAt": stamp(120), "answeredAt": stamp(1), "cost": 0.1}
        store.state["messages"].append(m)
        store.state["threads"]["T137"]["deciding"] = True
        return decisions.decide_next("T137", m, textrules.parse_summary(answer))

    def test_a_poll_of_running_checks_becomes_a_wait_that_wakes_once(self):
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "pending"}
        self.assertEqual(self.decide(), "park")
        t = store.state["threads"]["T137"]
        self.assertEqual(t["waitFor"]["conds"], [{"pr": "acme/app#414", "is": "green"}])
        self.assertEqual(self.started, [], "no poll is sent to the agent")
        self.assertIn("wait-set", self.kinds())
        self.assertNotIn("continue", self.kinds())
        waits.due()
        self.assertEqual(self.started, [])
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "green"}
        waits.due(time.time() + 1000)
        self.assert_woken_once("acme/app#414's checks are green", "Poll the checks")

    def test_failing_checks_wake_it_with_the_fact(self):
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "pending"}
        self.decide()
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "failed"}
        waits.due(time.time() + 1000)
        self.assert_woken_once("has failing checks")

    def test_without_a_known_pull_request_it_stays_a_continue(self):
        answer = POLL_REPLY.replace("acme/app#414", "the PR")
        self.assertEqual(self.decide(POLL_CONTINUE.replace("acme/app#414", "the PR"), answer), "continue")
        self.assertNotIn("waitFor", store.state["threads"]["T137"])

    def test_checks_that_are_not_pending_stay_a_continue(self):
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "green"}
        self.assertEqual(self.decide(), "continue")

    def test_an_ordinary_continue_is_not_touched(self):
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "pending"}
        reply = "DECISION: continue\nREASON: the fixtures are missing\nMESSAGE: Write the missing fixtures for acme/app#414 and run the tests."
        self.assertEqual(self.decide(reply), "continue")

    def test_a_message_that_mixes_a_poll_with_other_work_stays_a_continue(self):
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "pending"}
        mixed = ("DECISION: continue\nREASON: the checks are still running\n"
                 "MESSAGE: Poll the checks of acme/app#414 again, then fix the lint warnings in board/x.py and run the tests.")
        self.assertEqual(self.decide(mixed), "continue")
        self.assertNotIn("waitFor", store.state["threads"]["T137"])
        self.assertIn("fix the lint warnings", self.started[-1][1])

    def test_a_long_pure_poll_keeps_its_whole_instruction_in_the_wake(self):
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "pending"}
        long = "Poll the checks of acme/app#414 again and report. " + "Say which job is still running. " * 30
        self.decide(f"DECISION: continue\nREASON: still running\nMESSAGE: {long}")
        self.prs["acme/app#414"] = {"state": "OPEN", "checks": "green"}
        waits.due(time.time() + 1000)
        self.assertIn(long.strip()[-60:], self.woke()[0])

    def test_only_a_poll(self):
        self.assertTrue(waits.only_a_poll("Poll the CI again and report."))
        self.assertTrue(waits.only_a_poll("Check the PR's checks once more. Then report which job is running."))
        self.assertFalse(waits.only_a_poll("Poll the CI again, then fix the lint warnings and push."))
        self.assertFalse(waits.only_a_poll("Check the checks. Update the docs."))

    def test_the_readers(self):
        self.assertTrue(waits.poll_of_checks("Poll the CI again", "", "the checks are still running"))
        self.assertFalse(waits.poll_of_checks("Write the tests", "", "the checks are still running"))
        self.assertFalse(waits.poll_of_checks("Poll the CI again", "", "all green"))
        self.assertEqual(waits.pr_ref("see PR #12 and acme/app#414", "o/r"), "acme/app#414")
        self.assertEqual(waits.pr_ref("PR #12", "o/r"), "o/r#12")
        self.assertEqual(waits.pr_ref("PR #12"), "")
        self.assertEqual(waits.pr_ref("https://github.com/o/r/pull/9"), "o/r#9")

    def test_the_hands_off_brake_is_ten(self):
        from board import policy
        self.assertEqual(policy.LIMITS["continues_without_you"][0], 10)


if __name__ == "__main__":
    unittest.main()
