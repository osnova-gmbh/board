"""How the board decides and asks: optional and deferred items, a met goal with extras, a blocked continue split into
the part the thread may do and one precise question, a short REASON, ORCH's authority, and the thread rules.
All with fake inputs (no engine is called).  Run:  python -I tests\\test_decide_and_ask.py
"""
import os
import pathlib
import sys
import tempfile
import threading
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
        with store.lock:
            store._save_generation += 1
            store._dirty.clear()
            store.state.clear()
            store.state.update({"threads": {}, "messages": [], "permissions": []})
        if config.STATE_FILE.with_name("board.db").exists():
            with store._disk:
                store.board_store().write_state({"threads": {}, "messages": [], "permissions": []})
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


class NotDoneIsParked(Base):
    """B2, B9, B13 and 4 Dec ("accept as done" for tasks that are not done): an optional extra, or an item the user put
    off, is never a question and never "done". The thread is parked, with its buttons. Only an answer whose own lines
    say goal reached, nothing left and nothing asked can be complete, and nothing the engine writes changes that."""

    OPTIONAL = ("All four operations work; 190 tests pass.\nStill open: an optional paid test run of the agent.\n"
                "DONE: four operations built and tested\nLEFT: optional paid run\nNEEDS YOU: nothing\nGOAL REACHED: yes\n"
                "OPTION: Run bound agent (paid) | Run the bound agent once against the real model")
    FINISHED = "Built and tested.\nDONE: built\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"

    def test_engine_is_told_what_the_boards_check_found(self):
        self.reply = ("DECISION: park\nREASON: the only item left is an optional paid run the task doesn't need\n"
                      "WAITS FOR: your go-ahead for the paid run")
        self.assertEqual(self.decide(self.answered(self.OPTIONAL)), "park")
        self.assertEqual(len(self.engine_calls), 1, "one engine call, never a second one")
        prompt = self.engine_calls[0]
        self.assertIn("THE BOARD'S OWN CHECK of the agent's last answer: NOT FINISHED (left: optional paid run).", prompt)
        self.assertIn("complete is not available for this run: never reply complete.", prompt)
        self.assertIn("DECISION: continue | review | ask-user | park | pause | spawn", prompt)
        self.assertNotIn("DECISION: continue | review | ask-user | complete", prompt)

    def test_a_finished_answer_can_be_complete(self):
        self.reply = "DECISION: complete\nREASON: all four operations are built and tested against the task"
        self.assertEqual(self.decide(self.answered(self.FINISHED)), "complete")
        t = store.state["threads"]["T1"]
        self.assertTrue(t["complete"])
        self.assertNotIn("parked", t)
        self.assertEqual(t["status"], "need", "only the user's click moves a thread to done (4 Dec)")
        self.assertIn("accept as done", t["needs"])
        prompt = self.engine_calls[0]
        self.assertIn("complete is available, if you find it true.", prompt)
        self.assertIn("DECISION: continue | review | ask-user | complete | park | pause | spawn", prompt)

    def test_the_decision_waits_for_the_note_of_an_answer_that_looks_finished(self):
        # T65, 5 Dec: the engine said complete 5 s after the run, the note ("Not checked: …") landed after it, and the
        # thread was offered as done. Now the engine decides with the note in front of it
        msg = self.answered(self.FINISHED, summarizing=True)

        def note_lands():
            time.sleep(0.4)
            msg["summary"] = "Both folders now load.\nNot checked: whether the next run picks up the fix."
            msg.pop("summarizing")
        threading.Thread(target=note_lands, daemon=True).start()
        self.reply = ("DECISION: continue\nREASON: authority rule 1: checking its own fix is local work\n"
                      "MESSAGE: Run one Codex turn in the experiments folder and confirm it picks up the fix.")
        self.assertEqual(self.decide(msg), "continue")
        prompt = self.engine_calls[0]
        self.assertIn("NOT FINISHED (Not checked: whether the next run picks up the fix.)", prompt)
        self.assertIn("DECISION: continue | review | ask-user | park | pause | spawn", prompt)
        self.assertIn("confirm it picks up the fix", self.started[-1]["text"], "the agent is sent to close the gap")
        self.assertFalse(store.state["threads"]["T1"].get("complete"))

    def test_a_note_without_a_gap_leaves_complete_on_offer(self):
        msg = self.answered(self.FINISHED, summarizing=True)

        def note_lands():
            time.sleep(0.3)
            msg["summary"] = "Built and tested.\nThe full test suite ran: 356 passed, 1 skipped, 0 failed.\nNothing is needed from you."
            msg.pop("summarizing")
        threading.Thread(target=note_lands, daemon=True).start()
        self.reply = "DECISION: complete\nREASON: all four operations are built and tested against the task"
        self.assertEqual(self.decide(msg), "complete")
        self.assertIn("complete is available, if you find it true.", self.engine_calls[0])
        self.assertTrue(store.state["threads"]["T1"]["complete"])

    def test_only_an_answer_that_looks_finished_waits_and_never_for_long(self):
        msg = self.answered(self.OPTIONAL, summarizing=True)        # complete is not on offer anyway: decided at once
        began = time.time()
        decisions.wait_for_note(msg)
        self.assertLess(time.time() - began, 0.2)
        msg = self.answered(self.FINISHED)                          # its note is there already, or none is being written
        began = time.time()
        decisions.wait_for_note(msg)
        self.assertLess(time.time() - began, 0.2)
        msg = self.answered(self.FINISHED, summarizing=True)        # a note that never lands: the wait ends by itself,
        began = time.time()                                         # and the late note is checked when it lands
        decisions.wait_for_note(msg, secs=0.5)
        self.assertTrue(0.4 < time.time() - began < 3)

    def test_optional_paid_run_is_parked_with_its_button(self):
        # the engine says complete anyway: the board does not take it
        self.reply = "DECISION: complete\nREASON: all four operations are built and tested against the task"
        self.assertEqual(self.decide(self.answered(self.OPTIONAL)), "park")
        t = store.state["threads"]["T1"]
        self.assertFalse(t.get("complete"))
        self.assertEqual(t["status"], "need")
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])   # no waiting state: it says what is open
        self.assertEqual(t["parked"]["note"], "optional paid run")
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]], [("Run bound agent (paid)", False)])
        last = self.decisions()[-1]
        self.assertEqual((last["decision"], last["proposed"], last["waits_for"]), ("park", "complete", "optional paid run"))

    def test_items_the_user_deferred_are_parked_not_asked(self):
        self.reply = "DECISION: complete\nREASON: every part of the original task is built and proven"
        ans = ("Built and proven locally.\nDONE: built\nLEFT: Real publication and two Runtime/SDK follow-ups, deferred by you.\n"
               "NEEDS YOU: nothing\nGOAL REACHED: no\nOPTION: Publish | Publish it now")
        self.assertEqual(self.decide(self.answered(ans)), "park")
        t = store.state["threads"]["T1"]
        self.assertFalse(t.get("complete"))
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])
        self.assertIn("deferred by you", t["parked"]["note"])
        self.assertEqual([o["label"] for o in t["options"]], ["Publish"])

    def test_engine_park_is_taken_as_given(self):
        # the agent keeps asking for what the user put off; the engine knows it was put off: no question again (B13)
        self.reply = ("DECISION: park\nREASON: live model, authorization and publication were deferred by the user at 13:47\n"
                      "WAITS FOR: your go-ahead with objective, budget and dates\nOPTION: Go live | Start the live campaign run")
        ans = ("Done.\nDONE: all built\nLEFT: Live model, production authorization and publication remain unverified.\n"
               "NEEDS YOU: Go-ahead plus objective, budget, dates\nGOAL REACHED: no")
        self.assertEqual(self.decide(self.answered(ans)), "park")
        t = store.state["threads"]["T1"]
        self.assertFalse(t.get("complete"))
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])
        self.assertEqual(t["parked"]["note"], "your go-ahead with objective, budget and dates")
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]], [("Go live", False)])
        self.assertEqual(t["lastDecision"]["kind"], "park")
        last = self.decisions()[-1]
        self.assertEqual((last["decision"], last["waits_for"]), ("park", "your go-ahead with objective, budget and dates"))
        self.assertNotIn("proposed", last)
        self.assertEqual(self.started, [], "nothing is sent to a parked thread")

    def test_no_engine_reason_makes_an_open_question_done(self):
        # 4 Dec: a REASON saying "deferred by the user" used to switch the board's checks off
        self.reply = ("DECISION: complete\nREASON: the goal is met; live model, authorization and publication were "
                      "deferred by the user at 13:47\nOPTION: Go live | Start the live campaign run")
        ans = ("Done.\nDONE: all built\nLEFT: Live model, production authorization and publication remain unverified.\n"
               "NEEDS YOU: Go-ahead plus objective, budget, dates\nGOAL REACHED: no")
        self.assertEqual(self.decide(self.answered(ans)), "ask-user")
        t = store.state["threads"]["T1"]
        self.assertFalse(t.get("complete"))
        self.assertEqual(t["needs"], "Go-ahead plus objective, budget, dates")
        self.assertNotIn("waived", t["lastDecision"])
        self.assertIn("its own answer still asks you", t["lastDecision"]["reason"])

    def test_required_open_work_is_never_complete(self):
        self.reply = "DECISION: complete\nREASON: tests pass"
        ans = "Done.\nDONE: parser\nLEFT: CLI wiring still missing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
        self.assertEqual(self.decide(self.answered(ans)), "park")
        t = store.state["threads"]["T1"]
        self.assertFalse(t.get("complete"))
        self.assertEqual(t["status"], "need")
        self.assertEqual(t["parked"]["note"], "CLI wiring still missing")
        self.assertEqual((t["options"][0]["label"], t["options"][0]["rec"]), ("continue with LEFT", False))

    def test_a_note_that_still_names_something_open_takes_complete_back(self):
        self.reply = "DECISION: complete\nREASON: all four operations are built and tested against the task"
        for note in ("All four operations work.\nStill open: an optional paid test run of the agent.",
                     "Built.\nStill open: the CLI wiring is not done.",
                     "Built.\nNot yet tested: a run against a changed input."):
            with self.subTest(note=note):
                self.setUp()
                self.reply = "DECISION: complete\nREASON: all four operations are built and tested against the task"
                m = self.answered(self.FINISHED)
                self.assertEqual(self.decide(m), "complete")
                m["summary"] = note
                summaries.uncomplete_if_open(m)
                t = store.state["threads"]["T1"]
                self.assertFalse(t["complete"])
                self.assertEqual(t["status"], "need")
                self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])   # no waiting state: in needs you
                self.assertEqual(t["parked"]["note"], note.splitlines()[1])

    def test_no_engine_reason_keeps_complete_over_an_open_note(self):
        self.reply = "DECISION: complete\nREASON: the goal is met; publishing stays deferred by the user"
        m = self.answered(self.FINISHED)
        self.assertEqual(self.decide(m), "complete")
        m["summary"] = "Built.\nStill open: real campaign use and publishing."
        summaries.uncomplete_if_open(m)
        t = store.state["threads"]["T1"]
        self.assertFalse(t["complete"])
        self.assertIn("parked", t)

    def test_a_clean_note_keeps_complete(self):
        self.reply = "DECISION: complete\nREASON: all four operations are built and tested against the task"
        m = self.answered(self.FINISHED)
        self.decide(m)
        m["summary"] = "All four operations work and are tested. Nothing is still open."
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
        store.state["messages"].append({"principal": "user", "id": "u1", "thread": "T1", "text": "leave the merge", "at": stamp(30), "state": "answered"})
        self.reply = "DECISION: pause\nREASON: no progress on the parser\nASK USER: stuck"
        self.assertEqual(self.decide(self.answered("x\nDONE: d\nLEFT: l\nNEEDS YOU: nothing\nGOAL REACHED: no")), "pause")
        self.assertEqual(len(self.engine_calls), 1)

    def test_never_the_bare_words_a_decision(self):
        self.reply = "DECISION: ask-user\nREASON: the dependency choice changes the product"
        self.decide(self.answered("x\nDONE: d\nLEFT: l\nNEEDS YOU: nothing\nGOAL REACHED: no"))
        t = store.state["threads"]["T1"]
        self.assertNotEqual(t["needs"], "a decision")
        self.assertEqual(t["needs"], "")
        self.assertEqual(len(self.engine_calls), len(config.ENGINE_RETRY_WAITS) + 1)
        self.assertEqual(self.decisions()[-1]["decision"], "rest")


class HeldMergeRoute(Base):
    """22 Dec: the board held an agent's `gh pr merge 1267 --admin --merge`, and the engine sent it to post `/trunk
    merge` instead; the queue landed the pull request outside the board's merge path. After a held or refused merge
    step the engine's instruction never names another merge route."""

    HELD = "gh pr merge 1267 --admin --merge --match-head-commit " + "a" * 40
    DONE = "Fixed the parser.\nDONE: fixed\nLEFT: merge\nNEEDS YOU: nothing\nGOAL REACHED: no"

    def hold(self, state="waiting"):
        store.state["permissions"].append({"id": "p1", "thread": "T1", "run": "r1", "tool": "Bash", "state": state,
                                           "input": {"command": self.HELD}, "at": stamp(30),
                                           "policy": {"classes": ["merge-pr", "skip-checks"], "why": "held"}})

    def test_the_engine_is_told_never_to_name_another_merge_route(self):
        self.reply = "DECISION: park\nREASON: waits\nPUT OFF: outside\nWAITS FOR: the user"
        self.decide(self.answered(self.DONE))
        prompt = self.engine_calls[-1]
        self.assertIn("When the board held back or refused a merge step of this thread, never name another merge route", prompt)
        self.assertIn("`/trunk merge` or `/trunk merge --direct` comment", prompt)

    def test_a_queue_comment_around_a_held_merge_is_taken_out_and_the_rest_is_sent(self):
        for state in ("waiting", "deciding", "denied"):
            with self.subTest(state=state):
                store.state["permissions"].clear()
                self.started.clear()
                self.hold(state)
                self.reply = ("DECISION: continue\nREASON: green\nMESSAGE: Rerun pytest tests/test_parser.py and fix what "
                              "fails in parser.py. Then post a `/trunk merge` comment on PR #1267 so the queue lands it.")
                self.assertEqual(self.decide(self.answered(self.DONE)), "continue")
                sent = self.started[-1]["text"]
                self.assertIn("Rerun pytest tests/test_parser.py", sent)
                self.assertNotIn("so the queue lands it", sent)
                self.assertIn("don't merge another way", sent)
                self.assertIn("gh pr merge 1267 --admin", sent)
                self.assertNotIn("/trunk merge", str(store.state["threads"]["T1"].get("heldAsk") or ""))
                store.state["messages"][-1]["state"] = "answered"

    def test_a_continue_that_is_only_another_merge_route_parks_on_the_held_step(self):
        self.hold()
        for route in ("Post `/trunk merge --direct` on PR #1267.", "Enable auto-merge on PR #1267 with gh pr merge --auto.",
                      "Call gh api -X PUT repos/o/r/pulls/1267/merge to land it."):
            with self.subTest(route=route):
                self.reply = f"DECISION: continue\nREASON: green\nMESSAGE: {route}"
                self.assertEqual(self.decide(self.answered(self.DONE)), "park")
                self.assertEqual(self.started, [])
                t = store.state["threads"]["T1"]
                self.assertIn("merge step the board held back", t.get("waitsFor") or self.decisions()[-1].get("waits_for") or "")
                store.state["messages"][-1]["state"] = "answered"

    def test_without_a_held_merge_step_the_instruction_is_left_as_it_is(self):
        store.state["permissions"].append({"id": "p0", "thread": "T1", "state": "allowed", "input": {"command": self.HELD},
                                           "policy": {"classes": ["merge-pr", "skip-checks"]}})
        self.assertIsNone(decisions.merge_held("T1"))            # it went through: nothing is held
        msg = "Rerun pytest tests/test_parser.py and fix what fails in parser.py."
        self.assertEqual(decisions.without_merge_routes(msg), msg)
        self.assertEqual(decisions.without_merge_routes("Rerun pytest tests/test_parser.py now. Post `/trunk merge`."),
                         "Rerun pytest tests/test_parser.py now.")


class Prompts(Base):
    def test_engine_prompt_asks_one_sentence_and_knows_extras(self):
        store.state["messages"].append({"principal": "user", "id": "u0", "thread": "T1", "text": "Publishing waits for my go-ahead.",
                                    "at": stamp(300), "state": "answered", "answer": "ok"})
        self.reply = "DECISION: complete\nREASON: done"
        self.decide(self.answered("x\nDONE: d\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"))
        p = self.engine_calls[0]
        self.assertIn("REASON: <ONE short sentence", p)
        self.assertIn("**Optional extras**", p)           # the user's authority notes are in it
        self.assertIn("accept as done", p)
        self.assertIn("Publishing waits for my go-ahead.", p)
        self.assertIn("NEEDS YOU is a request, not a verdict", p)

    def test_orch_gets_authority(self):
        p = prompts.prompt_for("ORCH", {})
        self.assertIn("AUTHORITY", p)
        self.assertIn("Optional extras", p)
        self.assertIn("The orchestrator decides", p)
        self.assertNotIn("ONLY when the user asks", p)
        self.assertTrue(prompts.prompt_for("T1", {"prompt": "own"}).startswith("own"))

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
