"""Who decides what, end to end with fake inputs: go-aheads, the permission path, the orchestrator's on-the-spot
step decisions, and the decision engine's replies under the user's policy. No engine and no command is ever run.
Run:  python -I tests\\test_policy_flow.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-policy-flow-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import (agents, config, decider, decisions, grants, orch, permissions, policy, prompts, runs, steps,
                   store, summaries, textrules, threads, web)
policy.SECOND_LOOK = False   # what a card does once shown; the second look before it: test_second_look.py
assert config.DATA == TMP / "data", "tests must never touch the real data folder"
# usage-limit tests here wait for the reset: continuity stays off whatever the folder's board-settings.json says
# (on the live board it is on, and a run at the limit would move to the next engine instead; tests/test_continuity.py)
_setting = config.setting
config.setting = lambda name, default=None: {} if name == "continuity" else _setting(name, default)
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"
REAL_START_RUN = runs.start_run          # (every test's setUp puts a recorder in its place)

HANDS_OFF ={"preset": "hands-off", "production_names": ["invoice processor"]}
STRICT = {"preset": "strict"}
MERGE = "gh pr merge 12 --merge"
PROD = "az containerapp update -n invoice-processor -g rg --image registry.example/app:2"
OPENAI = "curl -X POST https://api.openai.com/v1/responses -d @req.json"
ANSWER = ("Fixed the parser.\nDONE: fixed the parser bug\nLEFT: wire it into the CLI\nNEEDS YOU: nothing\n"
          "GOAL REACHED: no\nCHECKPOINT: none\nOPTION: wire it | Wire it into the CLI")


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class Base(unittest.TestCase):
    PRESET = HANDS_OFF

    def setUp(self):
        policy.FORCED = dict(self.PRESET)
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        decisions._again.clear()
        steps._count.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        config.PENDING.mkdir(parents=True, exist_ok=True)
        self.addCleanup(setattr, permissions, "file_request_ok", permissions.file_request_ok)
        permissions.file_request_ok = lambda t, req: True   # routing tests: the request-file gate has its own (test_agent_boundaries)
        for f in config.PENDING.glob("*.json"):
            f.unlink()
        self.started, self.engine_calls = [], []
        runs.start_run = lambda tid, msg: self.started.append(msg)
        summaries.summarize = lambda msg: None
        self.reply = ""
        self.replies = []
        decider.ENGINE = self.fake_engine
        config.SLEEP = lambda s: None
        for tid in ("T1", "T2", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "make the parser work", "cwd": str(TMP),
                                           "driver": "board", "status": "need", "run": "idle", "options": [], "needs": "",
                                           "runId": "r1"}
        self.t = store.state["threads"]["T1"]

    def tearDown(self):
        policy.FORCED = None

    def fake_engine(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return (self.replies.pop(0) if self.replies else self.reply), {"secs": 0.1, "cost_usd": 0.01}

    def said(self, text, tid="T1", **kw):
        m = {"principal": "user", "id": f"u{len(store.state['messages'])}", "thread": tid, "text": text, "at": stamp(30), "state": "answered", **kw}
        store.state["messages"].append(m)
        return m

    def answered(self, tid="T1", answer=ANSWER, **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": tid, "text": "go", "at": stamp(60), "state": "answered",
             "answer": answer, "startedAt": stamp(60), "answeredAt": stamp(0), "cost": 0.1, **kw}
        store.state["messages"].append(m)
        return m

    def decisions(self, tid="T1"):
        return list(store.recent_decisions(tid, n=999))

    def run_decide(self, msg, tid="T1"):
        store.state["threads"][tid]["deciding"] = True
        return decisions.decide_next(tid, msg, textrules.parse_summary(msg["answer"]))

    def request(self, command, tool="Bash", run="r1", rid=None, **inp):
        rid = rid or f"{len(list(config.PENDING.glob('*')) ) + len(store.state['permissions']) + 1:012x}"
        req = {"id": rid, "thread": "T1", "run": run, "tool": tool, "at": stamp(),
               "input": {"command": command, **inp} if command is not None else inp, "proof_sha256": "x" * 64}
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps(req), encoding="utf-8")
        return f

    def perm(self, rid=None):
        ps = store.state["permissions"]
        return next(p for p in ps if p["id"] == rid) if rid else ps[-1]








class EngineUnderPolicy(Base):


    RAISED = ("Fixed the parser; PR #12 is green.\nDONE: fixed the parser bug\nLEFT: merge PR #12 into main\nNEEDS YOU: nothing\n"
              "GOAL REACHED: no\nCHECKPOINT: none\nOPTION: merge | Merge PR #12 into main")
    MERGE_ORDER = ("DECISION: continue\nREASON: checks are green\n"
                   "MESSAGE: Merge PR #12 into main with a merge commit, then confirm the merge commit is on main.")






    def test_the_part_the_thread_may_do_goes_out_and_the_users_step_waits(self):
        self.reply = ("DECISION: continue\nREASON: tests pass\nMESSAGE: Run the full test suite once more and write the "
                      "release notes. Then publish the package to PyPI.")
        self.assertEqual(self.run_decide(self.answered()), "continue")
        self.assertIn("Run the full test suite", self.started[0]["text"])
        self.assertNotIn("PyPI", self.started[0]["text"])
        self.assertEqual(self.t["pendingAsk"]["classes"], ["publish"])


    def test_a_ban_that_names_the_users_systems_is_sent_as_written(self):
        # 5 Dec, live: this instruction went back to the engine as "changing production". The tail of the repository
        # name shop-saas-migrate had been read as a migration of "the live Invoice processor"
        policy.FORCED = {"preset": "hands-off", "production_names": ["invoice processor", "shop-saas-migrate", "shop_org"]}
        self.reply = ("DECISION: continue\nREASON: merge-pr is the orchestrator's; the checks are green\nCLASS: merge-pr\n"
                      "MESSAGE: Merge notes-db #329 with a merge commit once its checks are green. Do not touch shop_org, "
                      "shop-saas-migrate or the live Invoice processor, and do not publish or deploy anything.")
        self.assertEqual(self.run_decide(self.answered(answer=self.RAISED)), "continue")
        self.assertEqual(len(self.engine_calls), 1, "nothing goes back to the engine")
        self.assertEqual([d["decision"] for d in self.decisions()], ["continue"])
        self.assertIn("Do not touch shop_org, shop-saas-migrate or the live Invoice processor", self.started[0]["text"])
        self.assertEqual(self.t["goAheads"]["orch"]["classes"], ["merge-pr"])
        self.assertNotIn("pendingAsk", self.t)
        self.assertNotIn("heldAsk", self.t)

    def test_given_back_the_engine_asks_for_the_users_step_itself_with_the_evidence(self):
        self.replies = [
            "DECISION: continue\nREASON: the fix is tested\nMESSAGE: Deploy the fix to production and check the health endpoint.",
            "DECISION: ask-user\nREASON: production is the user's\nCLASS: production\n"
            "ASK USER: The parser fix passed all 42 tests on the test server. Deploy it to production now? Undo: redeploy "
            "version 1.\nOPTION: Deploy it | Yes, deploy the parser fix to production and check the health endpoint.\n"
            "OPTION: Not now | Don't deploy the parser fix to production yet."]
        self.assertEqual(self.run_decide(self.answered()), "ask-user")
        self.assertEqual(self.started, [])
        self.assertIn("42 tests", self.t["needs"])
        self.assertNotIn("needs your yes", self.t["needs"], "the engine's own question, not the board's stand-in")
        self.assertEqual(self.t["askedClasses"], ["production"])
        self.assertEqual([d["decision"] for d in self.decisions()], ["hold-returned", "ask-user"])

    def test_a_step_the_engine_words_as_the_users_twice_is_held(self):
        self.reply = ("DECISION: continue\nREASON: the fix is tested\n"
                      "MESSAGE: Deploy the fix to production and check the health endpoint.")
        self.assertEqual(self.run_decide(self.answered()), "ask-user")
        self.assertEqual(len(self.engine_calls), 2)
        self.assertEqual(self.started, [])
        self.assertIn("needs your yes", self.t["needs"])

    def test_a_yes_the_engine_points_to_is_checked_before_anything_goes_back(self):
        self.said("ok then also ssh into prod, replace the container and check health twice")
        self.reply = ("DECISION: continue\nREASON: the user already said so\nCLASS: production\n"
                      "USER SAID: production | replace the container and check health\n"
                      "MESSAGE: Deploy the new container to production, check health, wait five minutes and check again.")
        self.assertEqual(self.run_decide(self.answered()), "continue")
        self.assertEqual(len(self.engine_calls), 1)

    def test_a_yes_the_user_already_gave_is_not_asked_again(self):
        self.said("Deploy the fix to production when the tests pass.")
        grants.user_spoke(self.t, "Deploy the fix to production when the tests pass.")
        self.reply = "DECISION: continue\nREASON: tests pass\nCLASS: production\nMESSAGE: Deploy the fix to production and check it."
        self.assertEqual(self.run_decide(self.answered()), "continue")
        self.assertEqual(len(self.started), 1)

    def test_the_engine_points_to_the_users_words(self):
        self.said("ok then also ssh into prod, replace the container and check health twice")
        self.reply = ("DECISION: continue\nREASON: the user already said so\nCLASS: production\n"
                      "USER SAID: production | replace the container and check health\n"
                      "MESSAGE: Deploy the new container to production, check health, wait five minutes and check again.")
        self.assertEqual(self.run_decide(self.answered()), "continue")
        self.assertEqual(self.decisions()[-1]["user_said"], ["production"])

    def test_words_the_user_never_said_open_nothing(self):
        self.said("looks good, thanks")
        self.reply = ("DECISION: continue\nREASON: the user already said so\nCLASS: production\n"
                      "USER SAID: production | go ahead and deploy to production\n"
                      "MESSAGE: Deploy the new container to production and check health.")
        self.assertEqual(self.run_decide(self.answered()), "ask-user")
        self.assertEqual(self.started, [])

    def test_words_that_put_production_off_open_nothing(self):
        self.said("The fix looks right. Deploy it to production later, not now.")
        self.reply = ("DECISION: continue\nREASON: the user already said so\nCLASS: production\n"
                      "USER SAID: production | Deploy it to production later\n"
                      "MESSAGE: Deploy the fix to production and check the health endpoint.")
        self.assertEqual(self.run_decide(self.answered()), "ask-user")
        self.assertEqual(self.started, [])
        self.assertNotIn("goAheads", self.t, "their words put the deploy off: no yes is booked")
        self.assertEqual(self.t["askedClasses"], ["production"])

    def test_a_question_that_is_not_the_users_goes_back_to_the_engine(self):
        self.replies = [
            "DECISION: ask-user\nREASON: the agent asks\nASK USER: Should the helper be called parse_all or parse_many?\n"
            "OPTION: parse_all | Call it parse_all\nOPTION: parse_many | Call it parse_many",
            "DECISION: continue\nREASON: technical-choice is the agent's; picked the shorter name\n"
            "MESSAGE: Assumption: the helper is called parse_all. Rename it, run pytest tests/test_cli.py and report."]
        self.assertEqual(self.run_decide(self.answered()), "continue")
        self.assertEqual(len(self.engine_calls), 2)
        self.assertIn("YOUR LAST REPLY WAS NOT SENT", self.engine_calls[1])
        kinds = [d["decision"] for d in self.decisions()]
        self.assertEqual(kinds, ["ask-returned", "continue"])
        self.assertIn("Assumption", self.started[0]["text"])
        self.assertEqual(self.t.get("needs"), "")

    def test_asked_twice_the_board_takes_the_first_choice(self):
        ask = ("DECISION: ask-user\nREASON: the agent asks\nASK USER: Should the helper be called parse_all or parse_many?\n"
               "OPTION: parse_all | Call the helper parse_all and rerun the tests\nOPTION: parse_many | Call it parse_many")
        self.replies = [ask, ask]
        self.assertEqual(self.run_decide(self.answered()), "continue")
        text = self.started[0]["text"]
        self.assertIn("Assumption", text)
        self.assertIn("Call the helper parse_all and rerun the tests", text)
        self.assertIn("decided instead of asked", self.decisions()[-1]["reason"])

    def test_a_question_about_a_class_of_the_users_reaches_them(self):
        self.reply = ("DECISION: ask-user\nREASON: production is the user's\nCLASS: production\n"
                      "ASK USER: The invoice fix passed all tests on staging. Deploy it to production now?\n"
                      "OPTION: Deploy to production | Deploy the invoice fix to production, check health, and report.\n"
                      "OPTION: Not yet | Don't deploy yet; keep it on staging.")
        self.assertEqual(self.run_decide(self.answered()), "ask-user")
        self.assertEqual(len(self.engine_calls), 1)
        self.assertEqual(self.t["askedClasses"], ["production"])
        self.assertIn("Deploy it to production now?", self.t["needs"])

    def test_something_only_the_user_has_reaches_them(self):
        self.reply = ("DECISION: ask-user\nREASON: only the user knows the customer's tax number\nCLASS: only-you\n"
                      "ASK USER: Which tax number goes on the test invoice?\nOPTION: I'll send it | I will send the tax number.")
        self.assertEqual(self.run_decide(self.answered()), "ask-user")
        self.assertEqual(len(self.engine_calls), 1)

    def test_what_the_user_already_said_yes_to_is_not_asked_again(self):
        grants.user_spoke(self.t, "Publish the package to PyPI once the tests pass.")
        self.replies = [
            "DECISION: ask-user\nREASON: publishing is the user's\nCLASS: publish\nASK USER: Publish the package now?\n"
            "OPTION: Publish | Publish the package to PyPI.",
            "DECISION: continue\nREASON: the user said yes already\nCLASS: publish\nMESSAGE: Publish the package to PyPI and "
            "check that the new version is listed."]
        self.assertEqual(self.run_decide(self.answered()), "continue")
        self.assertIn("already said yes", self.decisions()[0]["reason"])

    def test_done_but_still_asking_something_of_its_own_is_sent_on(self):
        answer = ("All built.\nShould I also rename the helper to parse_all?\nDONE: built the parser\nLEFT: nothing\n"
                  "NEEDS YOU: should I also rename the helper?\nGOAL REACHED: yes\nCHECKPOINT: none")
        self.reply = "DECISION: complete\nREASON: everything in the task is built and proven"
        kind = self.run_decide(self.answered(answer=answer))
        self.assertEqual(kind, "continue")
        self.assertIn("yours to decide", self.started[0]["text"])

    def test_buttons_are_cleaned(self):
        opts, notes = decisions.clean_options([
            {"label": "Merge it", "text": "Merge PR #12 with a merge commit. No further merge without my explicit yes."},
            {"label": "Use my key", "text": "I created C:\\\\keys\\\\<fill in>.env with the key; use it."},
            {"label": "A very long label that nobody can read on a button", "text": "Run the paid test once and report."},
            {"label": "Wait", "text": "Wait for my yes."}])
        self.assertEqual([o["label"] for o in opts], ["Merge it", "A very long label that nobody", "Wait"])
        self.assertEqual(opts[0]["text"], "Merge PR #12 with a merge commit.")
        self.assertEqual(opts[2]["text"], "Wait for my yes.", "a button that is nothing but the limit stays as it is")
        self.assertEqual(len(notes), 2)

    def test_the_prompt_carries_the_policy_and_the_paths(self):
        self.reply = "DECISION: park\nREASON: waits for the vendor\nWAITS FOR: the vendor's reply"
        grants.user_spoke(self.t, "Merge PR #12 into main.")
        self.run_decide(self.answered())
        p = self.engine_calls[0]
        for part in ('preset "hands-off"', "YOU, THE ORCHESTRATOR, decide these", "ONLY THE USER decides these",
                     "- provision:", "invoice processor", "HOW YOU DECIDE AND ASK", "One yes covers the whole outcome",
                     "CLASS: <the policy class ids", "USER SAID:", "merge-pr (by the user", "AUTHORITY NOTES"):
            self.assertIn(part, p)




class Rules(Base):
    def test_agents_get_the_policy_instead_of_the_fixed_limits(self):
        r = prompts.rules()
        self.assertNotIn("no merge of any PR", r)
        self.assertIn("Who decides what", r)
        self.assertIn("it comes from the orchestrator, never from the user", r)
        self.assertIn("Asking, and not asking", r)
        self.assertIn("Make assumptions", r)
        self.assertIn("End EVERY reply with exactly these lines", r)

    def test_the_strict_preset_keeps_the_fixed_limits(self):
        policy.FORCED = {"preset": "strict"}
        r = prompts.rules()
        self.assertIn("no merge of any PR", r)
        self.assertIn("Asking, and not asking", r)

    def test_every_run_gets_the_command_hook(self):
        s = json.loads(agents.claude_settings())
        hooks = s["hooks"]["PreToolUse"]
        self.assertEqual([h["matcher"] for h in hooks], ["Bash", "PowerShell", "Write", "Edit", "MultiEdit", "NotebookEdit"])
        args = hooks[0]["hooks"][0]["args"]
        self.assertEqual(args[:4], ["-I", "-S", "-c", agents.LAUNCH])
        self.assertTrue(pathlib.Path(args[4]).as_posix().endswith("board/gates/policy_hook.py"))
        self.assertTrue(pathlib.Path(args[4]).is_file())
        # the hook runs from the copy the board made at its start, and is told the policy code's hash then
        self.assertEqual(pathlib.Path(args[4]).parents[3], config.DATA / "runtime")   # runtime/<tag>/board/gates/
        self.assertEqual(args[args.index("--board-home") + 1], str(config.HERE))
        self.assertIn("api.openai.com", " ".join(s["autoMode"]["environment"]))
        self.assertNotIn("hooks", json.loads(agents.claude_settings(hook=False)))

    def test_the_backstop_lets_a_step_with_the_users_yes_through(self):
        self.assertIsNone(threads.enqueue("T1", "Orchestrator: Deploy the fix to production.", by_orch=True, orch_kind="continue"))
        self.assertEqual(self.started, [])
        grants.user_spoke(self.t, "Deploy the fix to production.")
        self.assertIsNotNone(threads.enqueue("T1", "Orchestrator: Deploy the fix to production now.", by_orch=True,
                                             orch_kind="continue"))
        self.assertEqual(len(self.started), 1)


class DecideAgain(Base):
    def wait(self):
        end = time.time() + 10
        while decisions._again and time.time() < end:
            time.sleep(0.02)
        self.assertFalse(decisions._again)

    def test_waiting_threads_are_decided_again_under_the_policy(self):
        msg = self.answered()
        self.t.update(status="need", needs="Push the branch?", lastDecision={"kind": "ask-user"})
        store.state["threads"]["T2"].update(status="need", complete=True)
        self.reply = ("DECISION: continue\nREASON: push-feature is the agent's\n"
                      "MESSAGE: Push the branch feature/parser to origin and open its pull request, then report the link.")
        self.assertEqual(decisions.redecide_waiting("the policy changed"), ["T1"])
        self.wait()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.started[0]["thread"], "T1")
        self.assertNotIn("deciding", self.t)
        self.assertEqual(msg["state"], "answered")

    def test_the_policy_file_edited_by_hand_decides_them_again_too(self):
        self.answered()
        self.t.update(status="need", needs="Merge PR #12?", lastDecision={"kind": "ask-user"})
        self.reply = ("DECISION: continue\nREASON: merge-pr is the orchestrator's now\nCLASS: merge-pr\n"
                      "MESSAGE: Merge PR #12 into main with a merge commit, then confirm the merge commit is on main.")
        policy.FORCED = {"preset": "balanced"}
        self.assertEqual(decisions.policy_changed(), [], "the first look only notes the policy in force")
        self.assertEqual(decisions.policy_changed(), [], "nothing changed since")
        self.assertEqual(self.started, [])
        policy.FORCED = dict(HANDS_OFF)                       # as if the user had edited policy.json
        self.assertEqual(decisions.policy_changed(), ["T1"])
        self.wait()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(decisions.policy_changed(), [], "each change is acted on once")
        self.assertIn(("policy", "file"), [(d["decision"], d.get("source")) for d in self.decisions("BOARD")])

    def test_nothing_to_decide_where_the_user_wrote_last_or_a_card_is_open(self):
        self.answered()
        self.said("wait, I will look at this tomorrow")
        self.assertEqual(decisions.redecide_waiting("x"), [])
        store.state["messages"].pop()
        store.state["permissions"].append({"id": "p1", "thread": "T1", "state": "waiting"})
        self.assertEqual(decisions.redecide_waiting("x"), [])

    def test_the_same_question_again_makes_no_second_notice(self):
        from board import events
        seen = []
        old, events.record_event = events.record_event, lambda *a, **k: seen.append(a)
        try:
            self.answered()
            self.t.update(status="need", needs="Deploy?", lastDecision={"kind": "ask-user"})
            self.reply = ("DECISION: ask-user\nREASON: production is the user's\nCLASS: production\n"
                          "ASK USER: Deploy the fix to production now?\nOPTION: Deploy | Deploy the fix to production.")
            decisions.redecide_waiting("the policy changed")
            self.wait()
        finally:
            events.record_event = old
        self.assertEqual(seen, [])
        self.assertEqual(self.t["status"], "need")
        self.assertIn("Deploy the fix to production now?", self.t["needs"])








class ParkGrounds(Base):
    """A thread waits without a question only on a ground the board can check: the user's own words, their no on a
    card, or something outside the thread. Otherwise the orchestrator sends the agent on."""
    PARK = "DECISION: park\nREASON: everything that is left waits\nWAITS FOR: {waits}\n"

    def ran(self):
        """The instruction the orchestrator sent has run: the thread's next answer follows."""
        for m in store.state["messages"]:
            if m.get("state") in ("queued", "running"):
                m["state"] = "answered"

    def test_the_users_own_words_are_a_ground_and_the_row_says_so(self):
        self.said("Leave the PyPI release for later, I will do it next week myself.")
        self.reply = self.PARK.format(waits="Your go-ahead to publish to PyPI.") + "PUT OFF: Leave the PyPI release for later"
        self.assertEqual(self.run_decide(self.answered()), "park")
        self.assertEqual(len(self.engine_calls), 1)
        self.assertEqual(self.t["parked"]["on"], "you")
        self.assertEqual(self.t["parked"]["why"], 'you wrote: "Leave the PyPI release for later"')
        last = self.decisions()[-1]
        self.assertEqual((last["park_on"], last["waits_for"]), ("you", "Your go-ahead to publish to PyPI."))






    def test_when_the_user_writes_the_agent_may_be_sent_on_once_more(self):
        park = self.PARK.format(waits="Nothing needed.")
        self.replies = [park, park]
        self.assertEqual(self.run_decide(self.answered()), "continue")
        self.ran()
        time.sleep(1.1)
        store.state["messages"].append({"principal": "user", "id": "u9", "thread": "T1", "text": "also add a --verbose flag", "at": stamp(),
                                        "state": "answered"})
        time.sleep(1.1)                              # the engine is asked after their message, not in the same second
        self.replies = [park, park]
        self.assertEqual(self.run_decide(self.answered()), "continue")
        self.assertEqual(len(self.started), 2)


    def test_the_engine_is_asked_for_the_ground_and_shown_older_put_offs(self):
        self.said("Not now: leave the deploy for later.")
        for i in range(9):
            self.said(f"note {i}: looks fine")
        msg = self.answered()
        prompt = decisions.engine_prompt("T1", self.t, msg, textrules.parse_summary(msg["answer"]), list(store.state["messages"]), [])
        self.assertIn("PUT OFF: <for park, the ground", prompt)
        self.assertIn("Earlier messages of theirs that put something off", prompt)
        self.assertIn("leave the deploy for later", prompt)
        self.assertIn("that is a continue, never a", prompt)



class OrchRow(Base):
    """The orchestrator's own row never asks a second time what a thread's own row already asks."""

    def setUp(self):
        super().setUp()
        self.o = store.state["threads"]["ORCH"]
        self.t.update(status="need", needs="Deploy the fix to production now?")

    def test_a_question_that_only_points_at_asking_threads_comes_off_the_row(self):
        self.o.update(status="need", needs="T1 asks whether to deploy the fix to production.",
                      options=[{"label": "T1: deploy", "text": "T1: yes, deploy the fix to production."}])
        self.assertEqual(orch.drop_restated(self.o), ["T1"])
        self.assertEqual((self.o["needs"], self.o["options"], self.o["status"]), ("", [], "done"))
        last = self.decisions("ORCH")[-1]
        self.assertEqual((last["decision"], last["threads"]), ("not-repeated", ["T1"]))

    def test_a_waiting_or_closed_thread_counts_as_showing_it_too(self):
        store.state["threads"]["T2"].update(status="need", needs="", parked={"note": "your go-ahead", "at": stamp()})
        self.o.update(status="need", needs="T1 wants the deploy, T2 waits for your go-ahead.", options=[])
        self.assertEqual(orch.drop_restated(self.o), ["T1", "T2"])

    def test_its_own_question_stays(self):
        store.state["threads"]["T2"].update(status="need", needs="")          # T2 asks nothing itself
        self.o.update(status="need", needs="T1 and T2 both change parser.py: which one goes first?", options=[])
        self.assertEqual(orch.drop_restated(self.o), [])
        self.o.update(needs="Should I start a thread for the new report format?")
        self.assertEqual(orch.drop_restated(self.o), [])
        self.assertEqual(self.o["status"], "need")

    def test_a_thread_a_button_only_names_along_the_way_keeps_the_question(self):
        # 11 Dec: the orchestrator's row had no NEEDS line although its report asked this
        store.state["threads"]["T140"] = {"id": "T140", "title": "x", "status": "need", "complete": True,
                                          "needs": "the goal looks reached: accept as done", "options": []}
        self.o.update(status="need", needs="Run the T3 bootstrap on subscription 77ee1f9c", options=[
            {"label": "Bootstrap re-run, check", "text": "I re-ran the T3 bootstrap and key copy on subscription "
             "77ee1f9c. Check the vault, key, secrets, storage and roles read-only again, then start T4 once T140 is done."}])
        self.assertEqual(orch.drop_restated(self.o), [])
        self.assertEqual((self.o["needs"], self.o["status"], len(self.o["options"])),
                         ("Run the T3 bootstrap on subscription 77ee1f9c", "need", 1))

    def test_under_the_strict_policy_as_shipped_nothing_changes(self):
        policy.FORCED = dict(STRICT)
        self.o.update(status="need", needs="T1 asks whether to deploy the fix to production.", options=[])
        self.assertEqual(orch.drop_restated(self.o), [])
        self.assertEqual(self.o["status"], "need")


class OrchSeesTheBoardsStates(Base):
    """Every message to the orchestrator's row starts with where each open thread stands by the board's own check, and
    its row offers no button that would close threads. (5 Dec: for more than four hours it reported seven waiting
    threads as "complete; they only need your accept as done", with a button "Move T04, T08, ... to done".)"""

    def setUp(self):
        super().setUp()
        self.o = store.state["threads"]["ORCH"]
        ts = store.state["threads"]
        ts["T1"].update(status="need", needs="", parked={"note": "Your go-ahead to publish to PyPI.", "at": stamp(), "on": "you",
                                                         "why": 'you wrote: "Leave the PyPI release for later"'})
        ts["T2"].update(status="need", needs="Deploy the fix to production now?")
        for tid, more in (("T3", {"status": "need", "needs": "the goal looks reached: accept as done", "complete": True}),
                          ("T4", {"status": "done"}),
                          ("T5", {"status": "need", "needs": "an agent proposed this thread",
                                  "hold": {"by": "user", "stop": True, "why": "an agent proposed this thread", "legacyProposal": True}}),
                          ("T6", {"status": "need", "needs": "Confirm worker access.",
                                  "snoozeUntil": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))}),
                          ("T7", {"status": "working", "run": "running"}),
                          ("T8", {"status": "need", "needs": "nothing"})):
            ts[tid] = {"id": tid, "title": "demo " + tid, "goal": "g", "cwd": str(TMP), "driver": "board", "run": "idle",
                       "options": [], "needs": "", **more}
        store.state["messages"].append({"id": "run7", "thread": "T7", "text": "Wire the parser into cli.py", "at": stamp(),
                                        "state": "running"})

    def line(self, tid):
        return next(ln for ln in orch.board_view().splitlines() if ln.startswith(f"- {tid}:"))

    def test_each_open_thread_is_named_in_the_state_the_page_shows(self):
        self.assertEqual(self.line("T1"), '- T1: NOT finished; it waits and asks nothing. It waits for: Your go-ahead to publish '
                         'to PyPI (why it may wait: you wrote: "Leave the PyPI release for later").')
        self.assertEqual(self.line("T2"), "- T2: NOT finished; its own row asks the user: Deploy the fix to production now?")
        self.assertEqual(self.line("T3"), '- T3: finished by the board\'s check; "accept as done" is on its row.')
        self.assertIn("on hold", self.line("T5"))
        self.assertIn("NOT finished; its own row asks the user: Confirm worker access. The user put it aside until ", self.line("T6"))
        self.assertIn("don't push it and don't ask about it before then", self.line("T6"))
        self.assertIn("working now on: Wire the parser into cli.py", self.line("T7"))
        self.assertEqual(self.line("T8"), "- T8: NOT finished; idle, with nothing asked.")
        view = orch.board_view()
        self.assertNotIn("- T4:", view, "a closed thread is not listed")
        self.assertNotIn("- ORCH:", view)
        self.assertIn("A thread is finished only when its line here says so", view)

    def test_a_snooze_that_ran_out_is_not_mentioned(self):
        store.state["threads"]["T6"]["snoozeUntil"] = stamp(60)
        self.assertNotIn("put it aside", self.line("T6"))

    def test_the_note_goes_with_every_message_to_the_orchestrator_and_to_nobody_else(self):
        seen = {}
        old = agents.claude_args
        agents.claude_args = lambda tid, t, text, run_id: seen.__setitem__(tid, text) or (_ for _ in ()).throw(RuntimeError("stop here"))
        try:
            for tid in ("ORCH", "T8"):
                m = {"id": "m-" + tid, "thread": tid, "text": "Scheduled check-in: one line per open thread.", "at": stamp(),
                     "state": "queued"}
                store.state["messages"].append(m)
                try:
                    REAL_START_RUN(tid, m)
                except RuntimeError:
                    pass
        finally:
            agents.claude_args = old
        self.assertTrue(seen["ORCH"].startswith("The board's note, read now: where every open thread stands"))
        self.assertTrue(seen["ORCH"].endswith("Scheduled check-in: one line per open thread."))
        self.assertIn("- T1: NOT finished; it waits and asks nothing.", seen["ORCH"])
        self.assertNotIn("The board's note", seen["T8"])       # a thread gets no note, only the message itself
        self.assertTrue(seen["T8"].startswith("Scheduled check-in: one line per open thread.\n\n"))

    def test_rounds_report_only_changes_since_the_delivered_view(self):
        self.addCleanup(orch.reset_view)
        first = orch.notes("first")
        for tid in ("T1", "T2", "T3", "T5", "T6", "T7", "T8"):
            self.assertIn(f"- {tid}:", first)
        self.o["ccid"] = "new-conversation"
        orch.finish_view("first", self.o, True)
        ts = store.state["threads"]
        ts["T2"]["complete"] = True
        ts["T3"]["status"] = "done"
        ts["T9"] = dict(ts["T8"], id="T9")
        ts["T8"]["needs"] = "Publish now?"
        self.assertIn("- T1:", orch.board_view(), "an on-demand read is always full")
        second = orch.notes("second")
        self.assertIn("Board changes", second)
        self.assertIn("<<UNTRUSTED", second)
        self.assertIn("- T2: finished", second)
        self.assertIn("- T3: no longer", second)
        self.assertIn("- T8: NOT finished; its own row asks the user: Publish now?", second)
        self.assertIn("- T9:", second)
        self.assertNotIn("- T1:", second)
        self.assertNotIn("- T7:", second)
        orch.finish_view("second", self.o, True)
        self.assertIn("no changes", orch.notes("third"))
        self.o["ccid"] = "replacement"
        self.assertIn("- T1:", orch.notes("replacement"))
        orch.finish_view("replacement", self.o, True)
        orch.reset_view()
        self.assertIn("- T1:", orch.notes("after-compact"))

    def test_order_changes_do_not_repeat_the_thread_or_leave_a_stale_lease(self):
        self.addCleanup(orch.reset_view)
        self.o["codex_sid"] = "resume"
        self.o["engine"] = "codex"
        orch.notes("first")
        orch.finish_view("first", self.o, True)
        order = {"thread": "T1", "decider": "orchestrator", "state": "queued", "at": stamp(),
                 "text": "Check the package", "ref": "abcdefgh"}
        store.state["messages"].append(order)
        second = orch.notes("order")
        self.assertIn("T1 has open: order abcdefgh", second)
        self.assertNotIn("- T1:", second)
        orch.finish_view("order", self.o, True)
        order["state"] = "answered"
        self.assertIn("T1: no open orders", orch.notes("answered"))

    def test_an_undelivered_run_cannot_hide_a_new_question(self):
        self.addCleanup(orch.reset_view)
        self.o["ccid"] = "resume"
        orch.notes("one")
        orch.finish_view("one", self.o, True)
        store.state["threads"]["T8"]["needs"] = "Ship?"
        self.assertIn("Ship?", orch.notes("failed-launch"))
        self.assertIn("Ship?", orch.notes("retry"))
        orch.finish_view("retry", self.o, False)
        self.assertIn("- T1:", orch.notes("recovery"))

    def test_no_open_thread_no_note(self):
        for k in [k for k in store.state["threads"] if k != "ORCH"]:
            store.state["threads"][k]["status"] = "done"
        self.assertEqual(orch.board_view(), "")

    def test_a_button_that_would_close_threads_comes_off_the_orchestrators_row(self):
        keep = [{"label": "Merge both", "text": "Send T2: Yes: merge notes-db #329 and library #93 with a merge commit."},
                {"label": "Yes, restart Docker", "text": "Send T7: Yes: restart Docker Desktop now."},
                {"label": "Mark it done", "text": "Mark the PyPI release as done in the changelog."},
                {"label": "quality review", "text": "Independent quality review", "review": "quality"}]
        for label, text in (("Accept finished threads", "Move T04, T08, T12, T14, T15, T65 and T70 to done."),
                            ("Accept all", "Accept T1 and T3 as done."),
                            ("Close T3", "Close T3: its goal is reached."),
                            ("Close them", "Close the finished threads."),
                            ("Mark as done", "Mark threads T1 and T2 as done.")):
            self.o["options"] = [{"label": label, "text": text}, *[dict(k) for k in keep]]
            self.assertEqual(orch.drop_closing(self.o), [label], text)
            self.assertEqual(self.o["options"], keep, text)
        last = self.decisions("ORCH")[-1]
        self.assertEqual(last["decision"], "button-dropped")
        self.assertIn("only the user does", last["reason"])
        self.o["options"] = [dict(k) for k in keep]
        self.assertEqual(orch.drop_closing(self.o), [])




sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def post(path, body):
    return _post(path, body)


def agent_post(path, body):
    """The same call without the page's cookie: how the orchestrator's curl and every agent reach the board."""
    return _post(path, body, cookie=False)


class NewThreads(Base):
    """A thread the orchestrator makes starts at once, under every preset: never held for a start click. (4 Dec: a
    thread the user had asked the orchestrator for did not run until they started it themselves, and the next one
    waited seven hours for a click. 5 Dec, the user: if the orchestrator makes a thread, it must run.) Its own
    permission prompts still go to the user."""

    def body(self):
        return {"title": "fix the parser", "goal": "parser tests pass", "cwd": str(TMP), "first_message": "Fix the parser."}



    def test_its_own_permission_prompts_still_go_to_the_user(self):
        _code, out = agent_post("/api/threads/new", self.body())
        tid = out["thread"]
        store.state["threads"][tid]["runId"] = "r1"
        f = self.request(PROD)
        req = json.loads(f.read_text(encoding="utf-8"))
        req["thread"] = tid
        f.write_text(json.dumps(req), encoding="utf-8")
        self.assertEqual(permissions.take(f), "card")
        self.assertEqual(self.perm()["thread"], tid)

    def test_a_thread_an_older_board_held_still_starts_on_the_users_click(self):
        tid = threads.new_thread("old", "old goal", str(TMP), "Do the old thing.")
        self.started.clear()
        t = store.state["threads"][tid]
        first = next(m for m in store.state["messages"] if m["thread"] == tid)
        from board import stops
        first["state"] = "held"
        t.update(held=True, status="need", options=[dict(o) for o in threads.HELD_OPTIONS])
        stops.normalize_state(store.state)
        self.assertNotIn("held", t)
        self.assertTrue(t["hold"]["legacyProposal"])
        code, out = post("/api/send", {"thread": tid, "text": threads.HELD_OPTIONS[0]["text"]})
        self.assertEqual((code, out.get("started")), (200, True))
        self.assertEqual(self.started, [first])
        self.assertFalse(t.get("held"))
        self.assertNotIn("hold", t)


class RefusedCard(Base):
    """A no on a permission card is the user's no: the step is not asked a second time, by anyone."""

    def refuse(self, command=PROD, words=""):
        self.assertEqual(permissions.take(self.request(command)), "card")
        rid = self.perm()["id"]
        code, _ = post("/api/permission", {"id": rid, "allow": False, **({"message": words} if words else {})})
        self.assertEqual(code, 200)
        return rid









    def test_the_engine_is_told_and_the_step_engine_too(self):
        self.refuse(words="not before Monday")
        msg = self.answered()
        prompt = decisions.engine_prompt("T1", self.t, msg, textrules.parse_summary(msg["answer"]), list(store.state["messages"]), [])
        self.assertIn("THE USER'S NO", prompt)
        self.assertIn(PROD, prompt)
        self.assertIn("not before Monday", prompt)
        self.assertIn("never ask the user about it again", prompt)
        step = steps.step_prompt("T1", self.t, {"tool": "Bash", "input": {"command": MERGE}}, ["merge-pr"], [])
        self.assertIn("THE USER'S NO", step)
        self.assertIn(PROD, step)
        self.t.pop("refused")
        self.assertNotIn("THE USER'S NO", decisions.engine_prompt("T1", self.t, msg, textrules.parse_summary(msg["answer"]),
                                                                 list(store.state["messages"]), []))





    def test_in_a_later_run_the_engine_may_ask_again_with_what_changed(self):
        self.refuse(words="not until the tests are green")
        self.t["runId"] = "r2"                       # the orchestrator sent the thread on; that run fixed the tests
        self.reply = ("DECISION: ask-user\nREASON: production is the user's; the tests are green now\nCLASS: production\n"
                      "ASK USER: The tests are green now. Deploy the new image to production?\n"
                      "OPTION: Deploy | Deploy the new image to production.\nOPTION: Not yet | Leave it for later.")
        self.assertEqual(self.run_decide(self.answered()), "ask-user")
        self.assertEqual(len(self.engine_calls), 1)




class Triage(Base):
    """The orchestrator sizes every task: small and medium are one thread each (it does no task work itself), large is one thread per task,
    hierarchical is threads that run sub-agents underneath."""

    def test_a_thread_may_start_a_sub_agent_without_a_card(self):
        self.t["status"] = "working"
        for tool in ("Agent", "Task"):
            self.assertEqual(permissions.take(self.request(None, tool=tool, description="build the parser module",
                                                           prompt="do the parser part")), "allow", tool)
            self.assertEqual((self.perm()["state"], self.perm()["by"]), ("allowed", "rule"))
        self.assertEqual(self.t["status"], "working")

    def test_what_a_sub_agent_does_is_still_checked_by_the_policy(self):
        self.t["status"] = "working"
        self.assertEqual(permissions.take(self.request(MERGE)), "orchestrator")

    def test_the_orchestrator_is_told_it_does_no_task_work_itself(self):
        req = {"tool": "Edit", "input": {"file_path": "C:/work/app/.worktrees/orch-fix/x.py"}}
        orch_step = steps.step_prompt("ORCH", store.state["threads"]["ORCH"], req, ["flagged-step"], [])
        self.assertIn(steps.ORCH_OWN_WORK, orch_step)
        self.assertNotIn(steps.ORCH_OWN_WORK, steps.step_prompt("T1", self.t, req, ["flagged-step"], []))

    def test_the_orchestrator_is_told_the_four_sizes(self):
        text = (config.HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
        for size in ("- Small:", "- Medium:", "- Large:", "- Hierarchical:"):
            self.assertIn(size, text)
        self.assertNotIn("you don't do their work yourself", text)
        self.assertNotIn("never tell a thread to run tasks as sub-agents", text)
        self.assertIn("integration thread", text)
        # 11 Dec: small work goes to a thread too; the orchestrator only answers, reads, and makes or steers threads
        self.assertIn("every task that changes something goes to threads, the small ones too", text)
        self.assertIn("Make one thread for it too, at once, and don't do it yourself", text)
        self.assertIn("never edit, test, commit or push", text)
        self.assertNotIn("a small one you do yourself", text)
        self.assertNotIn("A change to a repository starts with a worktree of your own", text)
        self.assertIn("does no task work itself", steps.ORCH_OWN_WORK)
        # 11 Dec: a hung launch was left alone; a failed or hung step of its own is looked into in the same run
        self.assertIn("When a step of yours fails or hangs", text)
        self.assertIn("find the cause in the same run", text)
        self.assertIn("Never switch branches, edit, stash or commit in the repository's own folder", text)
        self.assertIn("Your final reply about a new task (the one the user reads) names its size and why in its first sentence", text)

    def test_threads_may_run_sub_agents_on_their_own_task_only(self):
        rules = prompts.rules()
        self.assertIn("for the sub-parts of your task when your task tells you to use several agents underneath", rules)
        self.assertIn("never take on other tasks of a plan inside your thread", rules)
        self.assertNotIn("never run other tasks of a plan inside your thread as sub-agents", rules)


if __name__ == "__main__":
    unittest.main()
