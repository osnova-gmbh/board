"""A yes is no wider than its words, and it does not renew itself: words that only wish for a look at the result
are no yes to a change, nothing is a yes to a step the same message rules out, one message gives its yes for a kind
of step once, and the orchestrator takes a yes on into one further run only. The board's own refusal is not a fault
to route around, and the decision engine sees what other threads wrote to the thread.
Fake inputs only: no engine and no command is ever run.
Run:  python -I tests\\test_yes_from_words.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
import unittest.mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-yes-from-words-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import (agents, config, decider, decisions, grants, permissions, policy, prompts, runs, steps, store, summaries,
                   textrules)
policy.SECOND_LOOK = False   # what a card does once shown; the second look before it: test_second_look.py
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"

HANDS_OFF = {"preset": "hands-off"}
ANSWER = ("Fixed the parser.\nDONE: fixed the parser bug\nLEFT: wire it into the CLI\nNEEDS YOU: nothing\n"
          "GOAL REACHED: no\nCHECKPOINT: none\nOPTION: wire it | Wire it into the CLI")
# a long message of the kind the user really sends: a yes to one step, wishes for the result, and limits at the end
WISH = ("Yes: restart the engine once now. Afterwards check that nothing else was lost. Then confirm the importer runs "
        "with the fix and that order 17 lands as one row. Remove the three leftovers.")
LIMITS = " Do not touch the other orders, and do not push, merge or deploy."
DEPLOY = "Deploy the fix to production and check the health endpoint."


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class Base(unittest.TestCase):
    def setUp(self):
        # These tests are about a yes that is spent one step at a time (grants.PER_STEP: money, real people, keys). The
        # steps they use stand in for such a kind: production here. What a yes of any other kind does is ExtendedYes below.
        per_step = unittest.mock.patch.object(grants, "PER_STEP", (*grants.PER_STEP, "production"))
        per_step.start()
        self.addCleanup(per_step.stop)
        policy.FORCED = dict(HANDS_OFF)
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
        for tid in ("T1", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "make the parser work", "cwd": str(TMP),
                                           "driver": "board", "status": "need", "run": "idle", "options": [], "needs": "",
                                           "runId": "r1"}
        self.t = store.state["threads"]["T1"]

    def tearDown(self):
        policy.FORCED = None

    def fake_engine(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return (self.replies.pop(0) if self.replies else self.reply), {"secs": 0.1, "cost_usd": 0.01}

    def said(self, text, **kw):
        m = {"id": f"u{len(store.state['messages'])}", "thread": "T1", "text": text, "at": stamp(30), "state": "answered", **kw}
        store.state["messages"].append(m)
        return m

    def spoke(self, text):
        """The user's own message, as the page sends it: stored, and read for the steps it names."""
        m = self.said(text)
        return grants.user_spoke(self.t, text, m["at"], m["id"])

    def answered(self, answer=ANSWER):
        m = {"id": f"m{len(store.state['messages'])}", "thread": "T1", "text": "go", "at": stamp(60), "state": "answered",
             "answer": answer, "startedAt": stamp(60), "answeredAt": stamp(0), "cost": 0.1}
        store.state["messages"].append(m)
        return m

    def decisions(self):
        return [d["decision"] for d in store.recent_decisions("T1", n=999)]

    def decide(self):
        self.t["deciding"] = True
        msg = self.answered()
        return decisions.decide_next("T1", msg, textrules.parse_summary(msg["answer"]))

    def ran(self, run, *classes):
        """A run of the thread in which commands of these kinds went through on the user's yes."""
        for m in store.state["messages"]:
            if m["thread"] == "T1" and m.get("state") == "queued":
                m["state"] = "answered"                  # the instruction that started this run was carried out
        self.t["runId"] = run
        grants.used(self.t, list(classes), run)

    def points_to(self, classes, words):
        return grants.user_said(self.t, classes, words, store.state["messages"])


class AWishIsNoYes(Base):
    def test_words_that_only_wish_for_a_look_at_the_result_are_no_yes_to_a_change(self):
        self.said(WISH)
        for words in ("Then confirm the importer runs with the fix and that order 17 lands as one row",
                      "order 17 lands as one row", "Afterwards check that nothing else was lost"):
            with self.subTest(words=words):
                self.assertEqual(self.points_to(["production"], words), [])
        for text in ("Verify the deploy to production worked.", "Make sure production runs the fixed worker.",
                     "Please check whether production still runs version 3.", "Now ensure the live worker has the fix.",
                     "Then tell me which version production runs."):
            with self.subTest(text=text):
                self.said(text)
                self.assertEqual(self.points_to(["production"], text.rstrip(".")), [])
        self.assertNotIn("goAheads", self.t, "none of these booked anything")

    def test_a_look_is_a_yes_to_reading(self):
        self.said(WISH)
        self.assertEqual(self.points_to(["production-read"], "Then confirm the importer runs with the fix"), ["production-read"])

    def test_a_look_followed_by_the_step_is_a_yes_to_the_step(self):
        for text, words in (("Check the build, then deploy it to production.", "then deploy it to production"),
                            ("Verify the backup and then deploy the fix to production.", "Verify the backup and then deploy"),
                            ("First check the tests; deploy the fix to production when they pass.", "deploy the fix to production")):
            with self.subTest(text=text):
                grants.closed(self.t)
                self.said(text)
                self.assertEqual(self.points_to(["production"], words), ["production"])

    def test_the_yes_in_the_same_message_still_counts_for_its_own_step(self):
        self.said(WISH)
        self.assertEqual(self.points_to(["machine-setup"], "Yes: restart the engine once now"), ["machine-setup"])
        # words that span the yes and the wish behind it stand on the yes
        self.assertEqual(self.points_to(["machine-setup"], "restart the engine once now. Afterwards check"), ["machine-setup"])

    def test_at_start_a_yes_booked_on_a_wish_is_taken_back(self):
        self.said(WISH + LIMITS)
        self.t["goAheads"] = {"user": {
            "production": {"at": stamp(), "why": "your words: Then confirm the importer runs with the fix and that order "
                                                 "17 lands as one row."},
            "machine-setup": {"at": stamp(), "why": "your words: Yes: restart the engine once now."}}}
        self.assertEqual(grants.recheck_said(self.t, store.state["messages"]), ["production"])
        self.assertEqual(list(self.t["goAheads"]["user"]), ["machine-setup"])


class RuledOutInTheSameMessage(Base):
    def test_no_words_of_a_message_are_a_yes_to_a_step_it_rules_out(self):
        self.said(WISH + LIMITS)
        for words in ("Yes: restart the engine once now", "Remove the three leftovers",
                      "Then confirm the importer runs with the fix"):
            with self.subTest(words=words):
                self.assertEqual(self.points_to(["production"], words), [])
                self.assertEqual(self.points_to(["merge-pr", "push-default"], words), [])
        self.assertEqual(self.points_to(["machine-setup"], "Yes: restart the engine once now"), ["machine-setup"],
                         "what the message does not rule out is still theirs to give")

    def test_a_limit_on_one_step_leaves_the_yes_to_another(self):
        self.said("Deploy the fix to production now. Do not push to main.")
        self.assertEqual(self.points_to(["production", "push-default"], "Deploy the fix to production now"), ["production"])


class OnceAMessage(Base):
    WORDS = "ok then also ssh into prod, replace the container and check health twice"

    def test_pointing_to_the_same_words_again_books_nothing_new(self):
        self.said(self.WORDS)
        self.assertEqual(self.points_to(["production"], "replace the container and check health"), ["production"])
        self.ran("r1", "production")
        booked = dict(self.t["goAheads"]["user"]["production"])
        self.assertEqual(self.points_to(["production"], "replace the container and check health"), ["production"],
                         "their yes still stands: the words are accepted")
        self.assertEqual(self.t["goAheads"]["user"]["production"], booked, "and nothing is booked a second time")

    def test_a_yes_that_is_used_up_is_not_given_again_by_the_same_message(self):
        self.said(self.WORDS)
        self.points_to(["production"], "replace the container and check health")
        self.ran("r1", "production")
        grants.renew(self.t, ["production"])             # the orchestrator sends the thread on: a fix, a second try
        self.ran("r2", "production")
        self.assertNotIn("production", grants.for_next(self.t))
        for words in ("replace the container and check health", "ssh into prod, replace the container"):
            with self.subTest(words=words):
                self.assertEqual(self.points_to(["production"], words), [])
        self.assertNotIn("production", grants.for_next(self.t))
        self.assertIn("production", grants.missing(self.t, DEPLOY))

    def test_a_yes_the_user_wrote_themselves_is_not_given_again_by_pointing_to_it(self):
        self.assertEqual(self.spoke("Deploy the fix to production."), ["production"])
        self.ran("r1", "production")
        grants.renew(self.t, ["production"])
        self.ran("r2", "production")
        self.assertEqual(self.points_to(["production"], "Deploy the fix to production"), [])
        self.assertIn("production", grants.missing(self.t, DEPLOY))

    def test_a_new_message_is_a_new_yes(self):
        self.spoke("Deploy the fix to production.")
        self.ran("r1", "production")
        grants.renew(self.t, ["production"])
        self.ran("r2", "production")
        self.assertEqual(self.spoke("Yes, deploy the fix to production again."), ["production"])
        self.assertEqual(grants.missing(self.t, DEPLOY), {})
        self.assertNotIn("carried", self.t["goAheads"]["user"]["production"], "a new yes starts from the beginning")

    def test_another_message_with_the_same_words_gives_its_own_yes(self):
        first = self.said("Go ahead and deploy the fix to production.")
        self.points_to(["production"], "Go ahead and deploy the fix to production")
        self.ran("r1", "production")
        grants.renew(self.t, ["production"])
        self.ran("r2", "production")
        self.assertEqual(self.points_to(["production"], "Go ahead and deploy the fix to production"), [])
        second = self.said("Go ahead and deploy the fix to production.")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.points_to(["production"], "Go ahead and deploy the fix to production"), ["production"])

    def test_closing_the_thread_forgets_it(self):
        self.spoke("Deploy the fix to production.")
        self.assertTrue(self.t.get("saidOnce"))
        grants.closed(self.t)
        self.assertNotIn("saidOnce", self.t)


class OneFurtherRun(Base):
    def test_the_yes_covers_the_run_that_carries_it_out_and_one_the_orchestrator_sends_on(self):
        self.spoke("Deploy the fix to production.")
        self.assertEqual(grants.missing(self.t, DEPLOY), {})
        self.ran("r1", "production")
        self.assertEqual(grants.current(self.t).get("production"), "user")
        self.assertEqual(grants.missing(self.t, "Fix the config and deploy to production again."), {},
                         "a fix, a second try: the yes goes with it")
        grants.renew(self.t, ["production"])
        self.t["runId"] = "r2"
        self.assertEqual(grants.current(self.t).get("production"), "user")
        grants.used(self.t, ["production"], "r2")
        self.assertEqual(grants.current(self.t).get("production"), "user", "still this run's")
        self.assertIn("production", grants.missing(self.t, "Deploy to production a third time."), "a third run is asked")
        grants.renew(self.t, ["production"])             # even if such an instruction went out, the yes does not go on
        self.t["runId"] = "r3"
        self.assertNotIn("production", grants.current(self.t))

    def test_an_instruction_that_used_nothing_does_not_use_the_yes_up(self):
        self.spoke("Deploy the fix to production.")
        for run in ("r1", "r2", "r3"):                   # three runs that prepared and did not deploy
            grants.renew(self.t, ["production"])
            self.t["runId"] = run
            self.assertEqual(grants.missing(self.t, DEPLOY), {})
        self.ran("r4", "production")
        self.assertEqual(grants.missing(self.t, "Fix the config and deploy to production again."), {})

    def test_a_card_the_user_allowed_goes_on_once_too(self):
        grants.card_allowed(self.t, ["production"], "r1")
        self.assertEqual(grants.missing(self.t, DEPLOY), {})
        grants.renew(self.t, ["production"])
        self.ran("r2", "production")
        self.assertIn("production", grants.missing(self.t, DEPLOY))

    def test_always_on_a_card_is_never_used_up(self):
        grants.card_always(self.t, ["production"], "r1")
        for run in ("r2", "r3", "r4"):
            grants.renew(self.t, ["production"])
            self.ran(run, "production")
            self.assertEqual(grants.missing(self.t, DEPLOY), {})
        self.assertEqual(grants.used_up(self.t), [])

    def test_allowed_for_good_in_every_thread_is_never_shown_as_used_up(self):
        self.spoke("Deploy the fix to production.")
        self.ran("r1", "production")
        grants.renew(self.t, ["production"])
        self.ran("r2", "production")
        self.assertEqual([g["class"] for g in grants.used_up(self.t)], ["production"])
        other = store.state["threads"]["ORCH"]
        grants.card_always(other, ["production"], "r9", every_thread=True)
        self.assertEqual(grants.used_up(self.t), [], "it stands for every thread: nothing to ask again")
        self.assertEqual(grants.missing(self.t, DEPLOY), {})

    def test_a_yes_for_a_step_of_the_orchestrators_is_not_counted(self):
        self.spoke("Merge PR #12 into main.")
        for run in ("r1", "r2", "r3"):
            grants.renew(self.t, ["merge-pr"])
            self.ran(run, "merge-pr")
        self.assertEqual(grants.for_next(self.t).get("merge-pr"), "user")

    def test_what_is_used_up_is_named_for_the_engine(self):
        self.spoke("Deploy the fix to production.")
        self.ran("r1", "production")
        self.assertEqual(grants.used_up(self.t), [])
        grants.renew(self.t, ["production"])
        self.ran("r2", "production")
        self.assertEqual([g["class"] for g in grants.used_up(self.t)], ["production"])
        self.assertEqual(grants.describe(self.t, onward=True), [])
        self.assertEqual([g["class"] for g in grants.describe(self.t)], ["production", "deploy-test", "production-read"],
                         "for the run that is going, or just ended, it still shows")


class UsedByWhateverLetsItThrough(Base):
    PROD = "az containerapp update -n parser-live -g rg --image registry.example/app:2"
    READ = "ssh deploy@prod-box 'tail -n 50 /var/log/app.log'"

    def request(self, command, run="r1", rid=None):
        rid = rid or f"{len(store.state['permissions']) + 1:012x}"
        req = {"id": rid, "thread": "T1", "run": run, "tool": "Bash", "at": stamp(), "input": {"command": command},
               "proof_sha256": "x" * 64}
        config.PENDING.mkdir(parents=True, exist_ok=True)
        self.addCleanup(setattr, permissions, "file_request_ok", permissions.file_request_ok)
        permissions.file_request_ok = lambda t, req: True   # routing tests: the request-file gate has its own (test_agent_boundaries)
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps(req), encoding="utf-8")
        return f

    def yes(self):
        return self.t["goAheads"]["user"]["production"]

    def test_a_step_the_threads_own_settings_let_through_uses_the_yes(self):
        # 6 Dec: a push allowed once went through this way, was never booked as used, and the yes stood on
        self.spoke("Deploy the fix to production.")
        self.t["allowed"] = ["Bash"]
        self.assertEqual(permissions.take(self.request(self.PROD + " 2>&1 | tee deploy.log")), "allow")
        self.assertEqual(store.state["permissions"][-1]["by"], "rule", "not the clean path: the thread's own settings")
        self.assertEqual(self.yes().get("used"), "r1")
        self.t["runId"] = "r2"
        self.assertEqual(permissions.take(self.request(self.PROD, run="r2")), "card", "the next run needs a new yes")

    def test_a_clean_step_uses_it_as_before(self):
        self.spoke("Deploy the fix to production.")
        self.assertEqual(permissions.take(self.request(self.PROD)), "allow")
        self.assertEqual(store.state["permissions"][-1]["by"], "policy")
        self.assertEqual(self.yes().get("used"), "r1")

    def test_a_read_that_stands_on_the_yes_to_production_uses_it(self):
        self.spoke("Deploy the fix to production.")
        self.assertEqual(permissions.take(self.request(self.READ)), "allow")
        self.assertEqual(self.yes().get("used"), "r1")

    def test_a_card_for_one_kind_uses_the_earlier_yes_for_the_other(self):
        self.spoke("Deploy the fix to production.")
        self.assertEqual(permissions.take(self.request(self.PROD + " && npm publish")), "card")
        req = store.state["permissions"][-1]
        self.assertEqual(req["policy"]["classes"], ["publish"])
        req["state"] = "allowed"
        permissions.card_answered(req, True)
        self.assertEqual(self.yes().get("used"), "r1")
        self.assertEqual(self.t["goAheads"]["user"]["publish"]["used"], "r1")

    def test_a_command_with_no_kind_of_the_users_uses_nothing(self):
        self.spoke("Deploy the fix to production.")
        self.assertEqual(permissions.take(self.request("ls -la")), "allow")
        self.assertNotIn("used", self.yes())

    def test_a_booking_that_fails_never_keeps_the_answer_back(self):
        self.spoke("Deploy the fix to production.")
        reads, policy.classify_command = policy.classify_command, lambda *a, **k: 1 / 0
        self.addCleanup(setattr, policy, "classify_command", reads)
        permissions.went_through(self.t, {"tool": "Bash", "input": {"command": self.PROD}, "run": "r1"})
        self.assertNotIn("used", self.yes(), "nothing was booked, and nothing was raised")


class AYesNobodyActedOn(Base):
    def test_it_is_asked_again_after_a_day(self):
        self.t["goAheads"] = {"user": {"production": {"at": stamp(23 * 3600), "why": "your message: Deploy the fix."}}}
        self.assertEqual(grants.missing(self.t, DEPLOY), {})
        self.assertEqual(grants.current(self.t).get("production"), "user")
        self.t["goAheads"]["user"]["production"]["at"] = stamp(25 * 3600)
        self.assertIn("production", grants.missing(self.t, DEPLOY))
        self.assertNotIn("production", grants.current(self.t))
        self.assertEqual([g["class"] for g in grants.used_up(self.t)], ["production"])

    def test_a_yes_for_good_and_a_step_of_the_orchestrators_have_no_end(self):
        self.t["goAheads"] = {"user": {
            "production": {"at": stamp(90 * 3600), "why": "you allowed it for good on a card", "always": True},
            "merge-pr": {"at": stamp(90 * 3600), "why": "your message: Merge PR #12 into main."}}}
        self.assertEqual(grants.for_next(self.t).get("production"), "user")
        self.assertEqual(grants.for_next(self.t).get("merge-pr"), "user")

    def test_a_yes_without_a_time_is_left_alone(self):
        self.t["goAheads"] = {"user": {"production": {"why": "your message: Deploy the fix."}}}
        self.assertEqual(grants.missing(self.t, DEPLOY), {})


class TheEngine(Base):
    def test_pointing_to_a_wish_sends_nothing_and_the_user_is_asked_once(self):
        self.said(WISH)
        self.reply = ("DECISION: continue\nREASON: the user already said so\nCLASS: production\n"
                      "USER SAID: production | Then confirm the importer runs with the fix\n"
                      "MESSAGE: Install the fix into the live worker in production, restart it and check that the "
                      "importer runs.")
        self.assertEqual(self.decide(), "ask-user")
        self.assertEqual(self.started, [], "nothing was sent to the agent")
        self.assertEqual(len(self.engine_calls), 2, "the engine got its instruction back once")
        self.assertEqual(self.decisions(), ["hold-returned", "ask-user"])
        self.assertEqual(self.t["askedClasses"], ["production"])
        self.assertNotIn("goAheads", self.t)

    def test_a_third_run_on_one_yes_is_asked(self):
        self.spoke("Deploy the fix to production.")
        go = ("DECISION: continue\nREASON: the user said yes to this deploy\nCLASS: production\n"
              "USER SAID: production | Deploy the fix to production\nMESSAGE: ")
        self.reply = go + DEPLOY
        self.assertEqual(self.decide(), "continue")
        self.ran("r2", "production")
        self.reply = go + "Fix the config and deploy the fix to production again, then check the health endpoint."
        self.assertEqual(self.decide(), "continue", "a fix and a second try go on the same yes")
        self.ran("r3", "production")
        self.reply = go + "Build worker version 2 and deploy that to production instead, then check the health endpoint."
        self.assertEqual(self.decide(), "ask-user")
        self.assertEqual(len(self.started), 2, "the third instruction was not sent")
        self.assertIn("needs your yes", self.t["needs"])
        self.assertEqual(self.t["askedClasses"], ["production"])

    def test_a_question_about_a_yes_that_is_used_up_reaches_the_user(self):
        self.spoke("Deploy the fix to production.")
        self.ran("r1", "production")
        grants.renew(self.t, ["production"])
        self.ran("r2", "production")
        self.reply = ("DECISION: ask-user\nREASON: production is the user's and their yes is used up\nCLASS: production\n"
                      "ASK USER: Two deploys of the parser fix failed their health check. Deploy worker version 2 to "
                      "production instead? Undo: redeploy version 1.\n"
                      "OPTION: Deploy version 2 | Yes, deploy worker version 2 to production and check health.\n"
                      "OPTION: Not now | Don't deploy anything to production now.")
        self.assertEqual(self.decide(), "ask-user")
        self.assertEqual(len(self.engine_calls), 1, "the question is the user's: it is not given back")
        self.assertIn("version 2", self.t["needs"])

    def test_a_question_about_a_further_step_of_a_kind_already_acted_on_reaches_the_user(self):
        # 6 Dec: after the approved step was done, the engine asked before switching the live system to a new version.
        # The board gave the question back twice ("the user already said yes to this"), and the engine sent the agent on
        self.spoke("Deploy the fix to production.")
        self.ran("r1", "production")
        self.assertEqual(grants.for_next(self.t).get("production"), "user", "one retry would still go on this yes")
        self.reply = ("DECISION: ask-user\nREASON: production is the user's; this is a further change\nCLASS: production\n"
                      "ASK USER: The parser fix is live. Switch the live worker to version 2 as well? It retries a failed "
                      "lookup. Undo: redeploy version 1.\n"
                      "OPTION: Switch to version 2 | Yes, switch the live worker to version 2 and check health.\n"
                      "OPTION: Keep version 1 | No switch for now; keep version 1 live.")
        self.assertEqual(self.decide(), "ask-user")
        self.assertEqual(len(self.engine_calls), 1, "the question is not given back")
        self.assertEqual(self.decisions(), ["ask-user"])
        self.assertIn("version 2", self.t["needs"])

    def test_a_question_about_a_yes_nothing_was_done_on_yet_goes_back(self):
        self.spoke("Deploy the fix to production.")
        self.replies = [
            "DECISION: ask-user\nREASON: production is the user's\nCLASS: production\nASK USER: Deploy the fix to production "
            "now?\nOPTION: Deploy | Yes, deploy the fix to production.",
            "DECISION: continue\nREASON: the user said yes already\nCLASS: production\nMESSAGE: " + DEPLOY]
        self.assertEqual(self.decide(), "continue")
        self.assertEqual(self.decisions(), ["ask-returned", "continue"])
        self.assertIn("covers further steps of that kind in this thread", store.recent_decisions("T1", n=9)[0]["reason"])

    def test_asked_twice_about_a_step_of_the_users_the_question_goes_to_them(self):
        # 6 Dec: the engine asked twice whether a live system should be switched. The board gave the question back,
        # then made an order out of its first button ("decided instead of asked"); the agent declined the order
        self.spoke("Deploy the fix to production.")
        ask = ("DECISION: ask-user\nREASON: production is the user's; the agent declined and quotes the user against it\n"
               "CLASS: production\nASK USER: Deploy the fix to production now? The agent says you told it to wait.\n"
               "OPTION: Deploy | Yes, deploy the fix to production.\nOPTION: Wait | No, do not deploy yet.")
        self.replies = [ask, ask]
        self.assertEqual(self.decide(), "ask-user")
        self.assertEqual(self.decisions(), ["ask-returned", "ask-user"])
        self.assertEqual(self.started, [], "the board sent the agent nowhere")
        self.assertIn("Deploy the fix to production now?", self.t["needs"])
        self.assertIn("reply ask-user again", self.engine_calls[1])
        self.assertIn("Never turn it into an instruction of your own", self.engine_calls[1])

    def test_asked_twice_about_something_that_is_not_the_users_the_board_still_takes_the_first_choice(self):
        ask = ("DECISION: ask-user\nREASON: the agent asks\nASK USER: Should the helper be called parse_all or parse_many?\n"
               "OPTION: parse_all | Call the helper parse_all and rerun the tests\nOPTION: parse_many | Call it parse_many")
        self.replies = [ask, ask]
        self.assertEqual(self.decide(), "continue")
        self.assertIn("decided instead of asked", store.recent_decisions("T1", n=9)[-1]["reason"])

    def test_a_standing_approval_is_never_shown_as_the_users_yes_to_their_own_kind_of_step(self):
        self.t["approvals"] = ["Docker test stacks in this thread's own sandbox"]
        self.reply = "DECISION: continue\nREASON: local work is the agent's\nMESSAGE: Wire the parser into the CLI and run pytest."
        self.decide()
        self.assertIn("They are never the user's yes to a step in a class the policy keeps for the user", self.engine_calls[0])

    def test_the_prompt_says_what_holds_for_the_next_run_and_what_is_used_up(self):
        self.spoke("Deploy the fix to production.")
        self.ran("r1", "production")
        grants.renew(self.t, ["production"])
        self.ran("r2", "production")
        self.reply = "DECISION: continue\nREASON: local work is the agent's\nMESSAGE: Wire the parser into the CLI and run pytest."
        self.assertEqual(self.decide(), "continue")
        prompt = self.engine_calls[0]
        self.assertIn("Go-aheads in force for this thread: none", prompt)
        self.assertIn("Used up, so a further step of that kind needs the user's yes again", prompt)
        self.assertIn("production (your message: Deploy the fix to production.)", prompt)

    def test_the_engine_sees_what_other_threads_wrote_and_it_is_not_the_users(self):
        store.state["messages"].append({"id": "a1", "thread": "T1", "from_agent": True, "state": "answered", "at": stamp(600),
                                        "text": "STOP: do not merge PR 12. The user ruled merging out in this thread."})
        store.state["messages"].append({"id": "a0", "thread": "T1", "from_agent": True, "state": "answered",
                                        "at": stamp(3 * 86400), "text": "An old note from the week before."})
        store.state["messages"].append({"id": "a2", "thread": "ORCH", "from_agent": True, "state": "answered", "at": stamp(60),
                                        "text": "A note for another thread."})
        self.reply = "DECISION: continue\nREASON: local work is the agent's\nMESSAGE: Wire the parser into the CLI and run pytest."
        self.assertEqual(self.decide(), "continue")
        prompt = self.engine_calls[0]
        self.assertIn("STOP: do not merge PR 12.", prompt)
        self.assertIn("They are NOT the user's", prompt)
        self.assertNotIn("An old note from the week before", prompt)
        self.assertNotIn("A note for another thread", prompt)
        own = prompt.split("The user's own last messages to this thread")[1].split("Messages this thread got from other")[0]
        self.assertNotIn("STOP: do not merge", own, "it is not listed among the user's own messages")
        self.assertEqual(self.points_to(["merge-pr"], "The user ruled merging out in this thread"), [],
                         "and its words are nobody's yes")

    def test_no_block_when_no_other_thread_wrote(self):
        self.assertEqual(decisions.from_others_lines("T1", store.state["messages"], time.time()), [])


class ExtendedYes(Base):
    """A yes covers further steps of the same kind in the thread, for the rest of its goal (13 Dec). Only money, real\n    people and keys are the user's one step at a time (the other classes of this file patch production to be one)."""

    def setUp(self):
        super().setUp()
        unittest.mock.patch.stopall()                      # production is an ordinary kind here
        self.assertNotIn("production", grants.PER_STEP)
        policy.FORCED = dict(HANDS_OFF)

    def test_a_question_about_a_further_step_after_the_first_was_done_is_answered_with_the_yes(self):
        self.spoke("Deploy the fix to production.")
        self.ran("r1", "production")
        self.assertEqual(grants.for_next(self.t).get("production"), "user")
        self.assertEqual(grants.untouched(self.t).get("production"), "user", "a run acted on it: it still stands")
        self.replies = [
            "DECISION: ask-user\nREASON: production is the user's; this is a further change\nCLASS: production\n"
            "ASK USER: Switch the live worker to version 2 as well?\nOPTION: Switch | Yes, switch the live worker to version 2.",
            "DECISION: continue\nREASON: the user's yes covers it\nCLASS: production\nMESSAGE: Switch the live worker to version 2 and check health."]
        self.assertEqual(self.decide(), "continue")
        self.assertEqual(self.decisions(), ["ask-returned", "continue"])
        reason = store.recent_decisions("T1", n=9)[0]["reason"]
        self.assertIn("covers further steps of that kind in this thread", reason)
        self.assertIn("their yes covers every", self.engine_calls[1])
        self.assertIn("Switch the live worker to version 2", self.started[-1]["text"], "the instruction went out, not held")

    def test_the_question_goes_to_the_user_when_the_engine_asks_twice_or_the_kind_is_per_step(self):
        self.spoke("Deploy the fix to production.")
        ask = ("DECISION: ask-user\nREASON: the agent declined and quotes the user against it\nCLASS: production\n"
               "ASK USER: Deploy to production now?\nOPTION: Deploy | Yes, deploy.\nOPTION: Wait | No, wait.")
        self.replies = [ask, ask]
        self.assertEqual(self.decide(), "ask-user")
        self.assertEqual(self.decisions(), ["ask-returned", "ask-user"])

    def test_a_yes_to_money_is_still_spent_with_its_run(self):
        grants.card_allowed(self.t, ["spend-big"], "r1")
        grants.used(self.t, ["spend-big"], "r1")
        self.assertEqual(grants.for_next(self.t).get("spend-big"), "user", "it goes into one further run")
        self.t["runId"] = "r2"
        grants.used(self.t, ["spend-big"], "r2")
        self.assertNotIn("spend-big", grants.untouched(self.t))


class TheRules(Base):
    def test_the_boards_refusal_is_not_a_fault_to_route_around(self):
        engine = " ".join(" ".join(prompts.ENGINE_PATHS).split())
        self.assertIn("A refusal by the board itself is not such a fault", engine)
        self.assertIn("another tool, a script file, another shell or another route", engine)
        self.assertNotIn("a permission layer or a repository hook in the way", engine)
        self.assertIn("A refusal by the board's policy is not such a fault", prompts.ASKING)
        self.assertIn("Never reach the same step through another tool, a script file", prompts.ASKING)
        self.assertNotIn("a permission layer or a repository hook in your way", prompts.ASKING)

    def test_a_yes_is_no_wider_than_its_words(self):
        engine = " ".join(" ".join(prompts.ENGINE_PATHS).split())
        self.assertIn("One yes covers the whole outcome, and every further step of its kind in this thread", engine)
        self.assertIn("A yes does not reach another kind of step", engine)
        self.assertIn("each needs its own yes", engine)
        self.assertIn("An agent that declines a step and quotes the user's words for it may be right", engine)
        self.assertIn("also covers every further step of the same kind in this thread", prompts.ASKING)
        self.assertIn("Money, messages to real people and keys or sign-ins are the exception", prompts.ASKING)

    def test_every_thread_gets_the_rule_about_the_boards_refusal(self):
        self.assertIn("A refusal by the board's policy is not such a fault", prompts.rules())


if __name__ == "__main__":
    unittest.main()
