"""The board's own check of a finished report before it reaches the user (board/clearcheck.py): a question with no
buttons, a bare "Continue", a button that claims what has not happened, a status as the first line, the same question a
third time. A report with one goes back to its agent once; the answer to that is decided as usual.
Run:  python -m pytest tests/test_clear_check.py -q -p no:cacheprovider
"""
import os
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_fewer_questions as base

from board import clearcheck

decisions, store, textrules = base.decisions, base.store, base.textrules
assert os.environ["BOARD_DATA"] and base.config.DATA == base.TMP


def problems(answer, earlier=()):
    return clearcheck.problems(textrules.parse_summary(answer), answer, list(earlier))


GOOD = ("The fix is merged; it goes live when you restart the board.\nDONE: fix merged\nLEFT: restart\n"
        "NEEDS YOU: restart the board from the page menu\nGOAL REACHED: no\nCHECKPOINT: none\n"
        "OPTION: I restarted it, check | I restarted the board, check that the fix is live and report\n"
        "OPTION: Later, report as is | I will restart later; report what is left")


class Rules(unittest.TestCase):
    def test_a_clear_report_has_no_problem(self):
        self.assertEqual(problems(GOOD), [])
        self.assertEqual(problems("Merged.\nDONE: merged\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"), [])

    def test_a_question_without_buttons(self):
        a = "The parser is fixed.\nDONE: x\nLEFT: y\nNEEDS YOU: Should I merge PR 12 now?\nGOAL REACHED: no"
        self.assertTrue(any("no OPTION lines" in p for p in problems(a)))

    def test_nothing_to_ask_needs_no_buttons(self):
        self.assertEqual(problems("The parser is fixed.\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"), [])

    def test_bare_labels_name_no_object(self):
        for label in ("Continue", "Yes", "Merge", "OK", "Go ahead", "Approve"):
            a = f"The parser is fixed.\nDONE: x\nLEFT: y\nNEEDS YOU: merge PR 12\nGOAL REACHED: no\nOPTION: {label} | Merge PR 12 and report"
            self.assertTrue(any("names no object" in p for p in problems(a)), label)

    def test_labels_with_an_object_pass(self):
        a = "The parser is fixed.\nDONE: x\nLEFT: y\nNEEDS YOU: merge PR 12\nGOAL REACHED: no\nOPTION: Merge PR 413 | Merge PR 413 and report"
        self.assertEqual(problems(a), [])

    def test_a_button_that_claims_the_step_is_done(self):
        a = ("The parser is fixed.\nDONE: x\nLEFT: restart\nNEEDS YOU: restart the board\nGOAL REACHED: no\n"
             "OPTION: Board restarted | I restarted the board, check it")
        self.assertTrue(any("not true yet" in p for p in problems(a)))

    def test_a_status_as_the_first_line(self):
        a = "Review closed\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
        self.assertTrue(any("status" in p for p in problems(a)))

    def test_the_same_question_a_third_time(self):
        a = ("Build the five states?\nDONE: x\nLEFT: y\nNEEDS YOU: Build the five states?\nGOAL REACHED: no\n"
             "OPTION: Build the states | Build the five states in small steps\nOPTION: Not now | Not now")
        same = ["Build the five states?", "build the five states"]
        self.assertTrue(any("twice" in p for p in problems(a, same)))
        self.assertEqual(problems(a, same[:1]), [])


class SentBack(base.Base):
    ASK = "Should I merge PR 12 now?\nDONE: PR ready\nLEFT: merge\nNEEDS YOU: Should I merge PR 12 now?\nGOAL REACHED: no\nCHECKPOINT: none"

    def test_an_unclear_report_goes_back_once_without_the_engine(self):
        m = self.answered(answer=self.ASK, by_orch=True)
        self.assertEqual(self.decide(m), "clear-nudge")
        self.assertEqual(self.engine_calls, [])
        sent = [x for x in store.state["messages"] if x["thread"] == "T1" and x is not m]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].get("orch_kind"), "clear-nudge")
        self.assertIn("OPTION", sent[0]["text"])
        self.assertTrue(any(d.get("decision") == "clear-nudge" for d in self.decisions()))

    def test_the_answer_to_the_nudge_is_decided_as_usual(self):
        m = self.answered(answer=self.ASK, by_orch=True, orch_kind="clear-nudge")
        self.assertEqual(decisions.clear_nudge_due(m, textrules.parse_summary(m["answer"]), store.state["messages"]), [])

    def test_a_review_is_not_sent_back(self):
        m = self.answered(answer=self.ASK, review="quality")
        self.assertEqual(decisions.clear_nudge_due(m, textrules.parse_summary(m["answer"]), store.state["messages"]), [])

    def test_a_clear_report_is_not_sent_back(self):
        m = self.answered(answer=GOOD)
        self.assertEqual(decisions.clear_nudge_due(m, textrules.parse_summary(m["answer"]), store.state["messages"]), [])


if __name__ == "__main__":
    unittest.main()
