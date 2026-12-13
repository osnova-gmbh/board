"""Two loops seen live on 13 Dec.
(1) A run that ends only to wait ("Waiting for the suite result.", "I'll be notified when it ends.") is sent back once by
the board itself, to wait in the foreground, before the engine or the orchestrator sees it; the thread prompt forbids
ending a run to wait.
(2) An answer without its closing lines that says in plain words that it is finished ("Nothing is left in this thread.
The task is fully done.") reads as finished; one that says so while it names open work, asks or still waits does not.
Run:  python -I tests\\test_wait_and_prose_close.py
"""
import os
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_fewer_questions as base

from board import prompts

decisions, store, textrules = base.decisions, base.store, base.textrules
assert os.environ["BOARD_DATA"] and base.config.DATA == base.TMP


class EndedToWait(unittest.TestCase):
    def test_waiting_answers(self):
        for a in ("Waiting for the suite result.", "Waiting for the results.", "The suite is still running; I'll continue when it reports.",
                  "The previous run's destroy is still going; I'll be notified when it ends.",
                  "Init and OIDC login are through; apply is running.", "Waiting for the suite to finish."):
            self.assertTrue(textrules.ended_to_wait(a), a)

    def test_answers_with_closing_lines_are_no_wait(self):
        a = "Waiting for CI.\nDONE: pushed\nLEFT: CI result\nNEEDS YOU: nothing\nGOAL REACHED: no"
        self.assertFalse(textrules.ended_to_wait(a))

    def test_plain_answers_are_no_wait(self):
        self.assertFalse(textrules.ended_to_wait("I fixed the parser and the tests pass."))


class ProseFinished(unittest.TestCase):
    def test_plain_finished_answers(self):
        for a in ("Both pull requests are merged. Nothing is left in this thread. The task is fully done.",
                  "The review of #58 and #66 was delivered and both are merged. There is no further work to do.",
                  "PR #357 is merged and on main. LEFT: nothing. The goal is reached."):
            self.assertEqual(textrules.not_finished(a), "", a)

    def test_finished_words_next_to_open_work(self):
        for a in ("The task is done. Still open: the Docker re-check.",
                  "Nothing else is left. Should I merge it now?",
                  "The task is done, but the suite is still running.",
                  "Nothing is left on my side. LEFT: merge PR #12",
                  "Nothing is left in this thread. Build the images and publish them. That publish is your step.",
                  "Whether the GOAL REACHED line is right I can't say yet."):
            self.assertNotEqual(textrules.not_finished(a), "", a)

    def test_goal_no_wins_over_prose(self):
        a = "Nothing is left.\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: no"
        self.assertIn("not reached", textrules.not_finished(a))

    def test_no_closing_lines_and_no_finish_words_still_open(self):
        self.assertEqual(textrules.not_finished("I looked at the code."), "it doesn't say the goal is reached")


class Prompt(unittest.TestCase):
    def test_thread_prompt_forbids_ending_a_run_to_wait(self):
        text = prompts.rules()
        self.assertIn("Never end a run to wait", text)
        self.assertIn("gh run watch", text)


class Nudge(base.Base):
    def test_ended_to_wait_is_sent_back_once_without_the_engine(self):
        m = self.answered(answer="Waiting for the suite result.", by_orch=True)
        self.assertEqual(self.decide(m), "wait-nudge")
        self.assertEqual(self.engine_calls, [])
        sent = [x for x in store.state["messages"] if x["thread"] == "T1" and x is not m]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].get("orch_kind"), "wait-nudge")
        self.assertIn("foreground", sent[0]["text"])
        self.assertTrue(any(d.get("decision") == "wait-nudge" for d in self.decisions()))

    def test_second_wait_in_a_row_goes_the_usual_way(self):
        m = self.answered(answer="Waiting for the suite result.", by_orch=True, orch_kind="wait-nudge")
        self.reply = ""
        self.assertNotEqual(self.decide(m), "wait-nudge")

    def test_finished_answer_is_not_nudged(self):
        m = self.answered(answer="Merged.\nDONE: merged\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
        self.assertFalse(decisions.wait_nudge_due(m))


if __name__ == "__main__":
    unittest.main()
