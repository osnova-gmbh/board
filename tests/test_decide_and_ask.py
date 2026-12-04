"""How the board decides and asks: optional and deferred items, a met goal with extras, a blocked continue split into
the part the thread may do and one precise question, a short REASON, ORCH's authority, and the thread rules.
All with fake inputs (no engine is called).  Run:  python -I tests\\test_decide_and_ask.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-decide-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, decider, decisions, prompts, runs, store, summaries, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.started, self.engine_calls, self.reply = [], [], ""
        runs.start_run = lambda tid, msg: self.started.append(msg)
        summaries.summarize = lambda msg: None
        decider.ENGINE = self.fake_engine
        config.SLEEP = lambda s: None
        store.state["threads"]["T1"] = {"id": "T1", "title": "demo", "goal": "make the parser work", "cwd": str(TMP),
                                    "driver": "board", "status": "need", "run": "idle", "options": [], "needs": ""}

    def fake_engine(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return self.reply, {"secs": 0.1, "usage": {"input_tokens": 1}}

    def answered(self, answer, ago=0, **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": "T1", "text": "go", "at": stamp(ago + 60), "state": "answered",
             "answer": answer, "startedAt": stamp(ago + 60), "answeredAt": stamp(ago), "cost": 0.1, **kw}
        store.state["messages"].append(m)
        return m

    def decide(self, msg):
        t = store.state["threads"]["T1"]
        t["deciding"] = True
        t["options"] = textrules.parse_summary(msg["answer"])["options"]
        return decisions.decide_next("T1", msg, textrules.parse_summary(msg["answer"]))

    def decisions(self):
        return store.recent_decisions("T1", n=999)


class BlockingPart(unittest.TestCase):
    def test_optional_and_deferred_items_drop_out(self):
        for text in ("Still open: an optional paid test run of the agent.",
                     "Real publication and two Runtime/SDK follow-ups, deferred by you.",
                     "Live model run, production authorization, publication; deferred until inputs arrive.",
                     "Production authorization and publication: deferred, waiting for your inputs.",
                     "Still open: redirecting the old download address is optional and not done. "
                     "Your decision: whether you want that redirect added."):
            self.assertEqual(textrules.blocking_part(text), "", text)

    def test_required_items_stay(self):
        self.assertEqual(textrules.blocking_part("Write tests; optional: docs"), "Write tests")
        self.assertEqual(textrules.blocking_part("Tests deferred; rerun later"), "Tests deferred; rerun later")
        self.assertIn("real campaign use", textrules.blocking_part("Still open: real campaign use and publishing."))

    def test_own_summary_lines_ignore_optional_items(self):
        self.assertEqual(textrules.self_says_open("x\nLEFT: an optional paid run\nNEEDS YOU: nothing\nGOAL REACHED: no"), "")
        self.assertEqual(textrules.self_says_open("x\nNEEDS YOU: optional: redirect the old link if you want\nGOAL REACHED: yes"), "")
        self.assertIn("approve the push", textrules.self_says_open("x\nNEEDS YOU: approve the push\nGOAL REACHED: yes"))
        self.assertIn("not reached", textrules.self_says_open("x\nLEFT: wire the CLI\nNEEDS YOU: nothing\nGOAL REACHED: no"))


class CompleteWithExtras(Base):
    """B2, B9, B13 and the T15 note: optional or deferred items never withdraw complete; they become buttons."""

    def test_optional_paid_run_keeps_complete_and_shows_as_a_button(self):
        self.reply = "DECISION: complete\nREASON: all four operations are built and tested against the task"
        ans = ("All four operations work; 190 tests pass.\nStill open: an optional paid test run of the agent.\n"
               "DONE: four operations built and tested\nLEFT: optional paid run\nNEEDS YOU: nothing\nGOAL REACHED: yes\n"
               "OPTION: Run bound agent (paid) | Run the bound agent once against the real model")
        self.assertEqual(self.decide(self.answered(ans)), "complete")
        t = store.state["threads"]["T1"]
        self.assertTrue(t["complete"])
        self.assertEqual(t["status"], "need", "only the user's click moves a thread to done (4 Dec)")
        self.assertIn("accept as done", t["needs"])
        self.assertIn("Run bound agent (paid)", [o["label"] for o in t["options"]])

    def test_items_the_user_deferred_dont_reopen(self):
        self.reply = "DECISION: complete\nREASON: every part of the original task is built and proven"
        ans = ("Built and proven locally.\nDONE: built\nLEFT: Real publication and two Runtime/SDK follow-ups, deferred by you.\n"
               "NEEDS YOU: nothing\nGOAL REACHED: no\nOPTION: Publish | Publish it now")
        self.assertEqual(self.decide(self.answered(ans)), "complete")
        self.assertNotIn("What should happen with that", store.state["threads"]["T1"]["needs"])

    def test_engine_naming_items_deferred_is_taken(self):
        self.reply = ("DECISION: complete\nREASON: the goal is met; live model, authorization and publication were "
                      "deferred by the user at 13:47\nOPTION: Go live | Start the live campaign run")
        ans = ("Done.\nDONE: all built\nLEFT: Live model, production authorization and publication remain unverified.\n"
               "NEEDS YOU: Go-ahead plus objective, budget, dates\nGOAL REACHED: no")
        self.assertEqual(self.decide(self.answered(ans)), "complete")
        t = store.state["threads"]["T1"]
        self.assertEqual([o["label"] for o in t["options"]], ["Go live"])
        self.assertTrue(t["lastDecision"].get("waived"))
        self.assertTrue(self.decisions()[-1].get("waived"))

    def test_required_open_work_still_reopens(self):
        self.reply = "DECISION: complete\nREASON: tests pass"
        ans = "Done.\nDONE: parser\nLEFT: CLI wiring still missing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
        self.assertEqual(self.decide(self.answered(ans)), "ask-user")
        self.assertEqual(store.state["threads"]["T1"]["status"], "need")

    def test_summary_check_keeps_complete_over_optional_items(self):
        self.reply = "DECISION: complete\nREASON: all four operations are built and tested against the task"
        m = self.answered("Built.\nDONE: built\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
        self.decide(m)
        m["summary"] = "All four operations work.\nStill open: an optional paid test run of the agent."
        summaries.uncomplete_if_open(m)
        self.assertTrue(store.state["threads"]["T1"]["complete"])
        m["summary"] = "Built.\nStill open: the CLI wiring is not done."
        summaries.uncomplete_if_open(m)
        t = store.state["threads"]["T1"]
        self.assertFalse(t["complete"])
        self.assertEqual(t["status"], "need")

    def test_summary_check_takes_the_engines_waiver(self):
        self.reply = "DECISION: complete\nREASON: the goal is met; publishing stays deferred by the user"
        m = self.answered("Built.\nDONE: built\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
        self.decide(m)
        m["summary"] = "Built.\nStill open: real campaign use and publishing."
        summaries.uncomplete_if_open(m)
        self.assertTrue(store.state["threads"]["T1"]["complete"])


class BlockedContinue(Base):
    """B8: the user-only filter blocks a continue: the allowed part goes to the thread, the blocked step is logged and
    asked as one precise question with its button."""

    MSG = ("Fix review findings 1-4 in parser.py and rerun pytest tests/test_parser.py. "
           "Then combine it with PR #400 and merge into staging.")

    def test_allowed_part_is_sent_and_the_step_is_asked_after(self):
        self.reply = f"DECISION: continue\nREASON: rules 1 and 8: local fixes inside the goal\nMESSAGE: {self.MSG}"
        self.assertEqual(self.decide(self.answered("Review done.\nDONE: review\nLEFT: fixes\nNEEDS YOU: nothing\nGOAL REACHED: no")),
                         "continue")
        sent = self.started[-1]["text"]
        self.assertIn("Fix review findings 1-4", sent)
        self.assertNotIn("merge", sent.lower())
        log = self.decisions()[-1]
        self.assertIn("merge into staging", log["blocked"])
        self.assertEqual(log["proposed_message"], self.MSG)
        t = store.state["threads"]["T1"]
        self.assertIn("merge into staging", t["heldAsk"]["q"])
        # the fix run ends: the board asks the held step itself, without an engine call
        calls = len(self.engine_calls)
        store.state["messages"][-1]["state"] = "answered"
        kind = self.decide(self.answered("Fixed 1-4, tests pass.\nDONE: fixed\nLEFT: merge\nNEEDS YOU: nothing\nGOAL REACHED: no"))
        self.assertEqual(kind, "ask-user")
        self.assertEqual(len(self.engine_calls), calls)
        self.assertIn("merge into staging", t["needs"])
        self.assertNotEqual(t["needs"], "a decision")
        labels = [o["label"] for o in t["options"]]
        self.assertEqual(labels[0], "yes, go ahead", labels)
        self.assertIn("not now", labels)
        self.assertIn("merge into staging", t["options"][0]["text"])
        self.assertNotIn("heldAsk", t)

    def test_fully_blocked_continue_asks_at_once(self):
        self.reply = "DECISION: continue\nREASON: rule 1\nMESSAGE: Merge PR #400 into staging now."
        self.assertEqual(self.decide(self.answered("x\nDONE: d\nLEFT: l\nNEEDS YOU: nothing\nGOAL REACHED: no")), "ask-user")
        t = store.state["threads"]["T1"]
        self.assertEqual(self.started, [])
        self.assertIn("Merge PR #400 into staging", t["needs"])
        self.assertEqual(t["options"][0]["label"], "yes, go ahead")
        self.assertIn("Merge PR #400", self.decisions()[-1]["blocked"])

    def test_a_user_message_drops_the_held_question(self):
        t = store.state["threads"]["T1"]
        t["heldAsk"] = {"q": "Merge PR #400 into staging.", "at": stamp(120), "why": "rule 1"}
        store.state["messages"].append({"id": "u1", "thread": "T1", "text": "leave the merge", "at": stamp(30), "state": "answered"})
        self.reply = "DECISION: pause\nREASON: no progress on the parser\nASK USER: stuck"
        self.assertEqual(self.decide(self.answered("x\nDONE: d\nLEFT: l\nNEEDS YOU: nothing\nGOAL REACHED: no")), "pause")
        self.assertEqual(len(self.engine_calls), 1)

    def test_never_the_bare_words_a_decision(self):
        self.reply = "DECISION: ask-user\nREASON: the dependency choice changes the product"
        self.decide(self.answered("x\nDONE: d\nLEFT: l\nNEEDS YOU: nothing\nGOAL REACHED: no"))
        t = store.state["threads"]["T1"]
        self.assertNotEqual(t["needs"], "a decision")
        self.assertIn("dependency choice", t["needs"])


class Prompts(Base):
    def test_engine_prompt_asks_one_sentence_and_knows_extras(self):
        store.state["messages"].append({"id": "u0", "thread": "T1", "text": "Publishing waits for my go-ahead.",
                                    "at": stamp(300), "state": "answered", "answer": "ok"})
        self.reply = "DECISION: complete\nREASON: done"
        self.decide(self.answered("x\nDONE: d\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"))
        p = self.engine_calls[0]
        self.assertIn("REASON: <ONE short sentence", p)
        self.assertIn("Accept as done", p)
        self.assertIn("Publishing waits for my go-ahead.", p)
        self.assertIn("NEEDS YOU is a request, not a verdict", p)

    def test_orch_gets_authority(self):
        p = prompts.prompt_for("ORCH", {})
        self.assertIn("AUTHORITY", p)
        self.assertIn("Optional extras", p)
        self.assertIn("The orchestrator decides", p)
        self.assertNotIn("ONLY when the user asks", p)
        self.assertEqual(prompts.prompt_for("T1", {"prompt": "own"}), "own")

    def test_authority_rules(self):
        a = (HERE / "authority.example.md").read_text(encoding="utf-8")
        for part in ("Optional extras", "Small defaults", "own cleanup", "already put off"):
            self.assertIn(part, a)

    def test_thread_rules(self):
        self.assertIn("board's own folder is the board itself", prompts.RULES)
        self.assertIn("may name threads", prompts.RULES)
        self.assertIn("Commit only files you changed in your own runs", prompts.RULES)
        self.assertIn("never git add -A", prompts.RULES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
