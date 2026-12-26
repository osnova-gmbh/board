"""A finished answer is read as finished whatever form its closing lines take: bold labels in any case with the colon
inside the bold, a bare GOAL REACHED at the very end, and a note or NEEDS YOU line that only asks the user to press the
board's accept button. Each of these kept a finished thread open on 11-13 Dec: it was sent on about its own wording
six to twelve times and then put to the user ("the board's wording check keeps refusing to close it").
Run:  python -I tests\\test_closing_lines_forms.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-closing-forms-")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import status, textrules


class BoldLabels(unittest.TestCase):
    def test_bold_title_case_labels_inline(self):
        a = ("The purge is built. - **Done:** A suspended tenant can now be purged. CI was green on all nine jobs. "
             "- **Left:** nothing. **Needs you:** nothing. **Goal reached:** yes. The thread is closed.")
        s = textrules.parse_summary(a)
        self.assertTrue(s["goal_reached"].startswith("yes"))
        self.assertEqual(s["left"], "nothing.")
        self.assertEqual(textrules.not_finished(a), "")

    def test_bold_labels_still_read_what_is_left(self):
        a = "Built it. **Left:** wire it into the CLI. **Needs you:** nothing. **Goal reached:** no."
        self.assertIn("goal is not reached", textrules.not_finished(a))

    def test_bold_word_in_prose_is_no_label(self):
        a = "Notes: the **left** panel moved.\nDONE: moved it\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
        self.assertEqual(textrules.parse_summary(a)["done"], "moved it")
        self.assertEqual(textrules.not_finished(a), "")


class EmptyLeft(unittest.TestCase):
    def test_empty_left_line_is_nothing_left(self):
        a = "Draft PR is green. LEFT: NEEDS YOU: nothing GOAL REACHED: yes"
        self.assertEqual(textrules.not_finished(a), "")

    def test_missing_left_line_still_counts(self):
        a = "Draft PR is green.\nNEEDS YOU: nothing\nGOAL REACHED: yes"
        self.assertEqual(textrules.not_finished(a), "it has no LEFT line")


class ScopedCompletion(unittest.TestCase):
    REPORT = "DONE: implementation and tests complete\nLEFT: {}\nNEEDS YOU: {}\nGOAL REACHED: yes"

    def test_explicit_scope_notes_and_no_action_phrases_close(self):
        for left, needs in (
            ("Nothing (skipped fixtures are unrelated to this scope)", "No action required"),
            ("Nothing; out-of-scope items noted above", "No user action required."),
            ("None (legacy tests are out of scope).", "No action needed"),
            ("None; legacy fixtures are outside this task.", "No further action needed"),
        ):
            with self.subTest(left=left, needs=needs):
                answer = self.REPORT.format(left, needs)
                self.assertEqual(textrules.not_finished(answer), "")
                self.assertEqual(textrules.asks_user(answer), "")
                self.assertEqual(textrules.waits_note(answer), "")

    def test_exceptions_and_missing_verification_keep_the_report_open(self):
        for left in (
            "Nothing except pushing the PR",
            "Nothing, but tests haven't run yet",
            "Unproven: nothing was built",
            "None (tests still need to run)",
            "Nothing (skipped fixtures are unrelated, but run the smoke test)",
            "Nothing (must run tests and skipped fixtures are unrelated)",
            "Nothing; out-of-scope items noted above; push the PR",
        ):
            with self.subTest(left=left):
                self.assertTrue(textrules.not_finished(self.REPORT.format(left, "No action required")))

    def test_no_action_wording_cannot_hide_a_request(self):
        for needs in ("No action required except approval", "No action needed yet", "No further action needed?",
                      "No user action required. Please deploy."):
            with self.subTest(needs=needs):
                answer = self.REPORT.format("Nothing", needs)
                self.assertTrue(textrules.not_finished(answer))
                self.assertTrue(textrules.asks_user(answer))


class BareGoalReached(unittest.TestCase):
    def test_bare_label_at_the_end_is_yes(self):
        a = "The review is delivered and both pull requests are merged. LEFT: nothing. GOAL REACHED"
        self.assertEqual(textrules.parse_summary(a).get("goal_reached"), "yes")
        self.assertEqual(textrules.not_finished(a), "")

    def test_bare_label_on_its_own_line(self):
        a = "Merged.\nDONE: merged\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED"
        self.assertEqual(textrules.not_finished(a), "")

    def test_bare_label_does_not_hide_what_is_left(self):
        a = "Half of it. LEFT: the CLI wiring. GOAL REACHED"
        self.assertIn("CLI wiring", textrules.not_finished(a))

    def test_goal_reached_in_prose_mid_text_is_not_yes(self):
        a = "Whether the GOAL REACHED line is right I can't say yet. LEFT: nothing"
        self.assertNotEqual(textrules.parse_summary(a).get("goal_reached"), "yes")
        self.assertNotEqual(textrules.not_finished(a), "")


class AcceptButtonOnly(unittest.TestCase):
    ANSWER = "PR #356 is merged and green.\nDONE: merged #356\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"

    def test_note_asking_to_press_accept_is_no_open_item(self):
        for note in ("Your call: press accept on the board yourself, since the agent cannot press it.",
                     "Your call: click accept on this task on the board yourself.",
                     "Decision for you: click the board's Accept as done button."):
            self.assertEqual(textrules.not_finished(self.ANSWER, note), "", note)

    def test_needs_you_asking_to_accept_asks_nothing(self):
        a = self.ANSWER.replace("NEEDS YOU: nothing", "NEEDS YOU: please click accept as done yourself")
        self.assertEqual(textrules.asks_user(a), "")
        self.assertEqual(textrules.not_finished(a), "")

    def test_accept_then_deploy_in_needs_you_still_asks_the_deploy(self):
        # quality review, 13 Dec: the NEEDS YOU checks used the bare close pattern, so this line read as a close request
        # only, and the deploy in it never reached the user
        a = self.ANSWER.replace("NEEDS YOU: nothing", "NEEDS YOU: accept as done, then deploy")
        self.assertEqual(textrules.asks_user(a), "accept as done, then deploy")
        self.assertIn("accept as done, then deploy", textrules.lines_say_open(a))
        self.assertIn("deploy", textrules.self_says_open(a))
        self.assertIn("deploy", textrules.waits_note(a))
        self.assertNotEqual(textrules.not_finished(a), "")

    def test_close_only_is_an_allow_list(self):
        # quality review, 13 Dec: a list of the words that make a second ask missed push, key, customer and merge
        for s in ("accept as done", "please click accept as done yourself", "move it to done", "Close T114.",
                  "Your call: press accept on the board yourself, since the agent cannot press it.",
                  "Decision for you: click the board's Accept as done button."):
            self.assertTrue(textrules.close_only(s), s)
        for s in ("accept as done, then deploy", "accept as done and push", "accept as done and push the branch",
                  "accept as done and add the API key", "accept as done and tell the customer",
                  "accept as done, merge PR #12", "accept as done and rotate the token",
                  "Sign in to ChatGPT and Obsidian in that window, then close it."):
            self.assertFalse(textrules.close_only(s), s)
            a = self.ANSWER.replace("NEEDS YOU: nothing", "NEEDS YOU: " + s)
            self.assertEqual(textrules.asks_user(a), s.rstrip("."), s)
            self.assertNotEqual(textrules.not_finished(a), "", s)
            self.assertFalse(status._closes_only({"label": "Go on", "text": s}), s)

    def test_a_button_that_also_deploys_is_no_close_button(self):
        self.assertFalse(status._closes_only({"label": "Go on", "text": "accept as done, then deploy"}))
        self.assertTrue(status._closes_only({"label": "Go on", "text": "accept as done"}))

    def test_other_asks_in_the_note_still_count(self):
        note = "Your call: press accept, then decide whether to keep the trial database."
        self.assertNotEqual(textrules.not_finished(self.ANSWER, note), "")

    def test_open_work_next_to_the_accept_ask_still_counts(self):
        note = "Your call: press accept. Still open: the Docker re-check on the PC."
        self.assertIn("Docker", textrules.not_finished(self.ANSWER, note))


if __name__ == "__main__":
    unittest.main()
