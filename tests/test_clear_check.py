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


def report(needs, *options):
    return ("The parser is fixed.\nDONE: x\nLEFT: y\nNEEDS YOU: " + needs + "\nGOAL REACHED: no" +
            "".join("\nOPTION: " + o for o in options))


# plain requests for a step, with no question mark and none of the old verb list: they asked and had no button
REQUESTS = ["Merge PR #412 into main", "merge PR 412 once CI is green", "Push the branch and open the pull request",
            "push the fix to origin", "Deploy the images to staging", "deploy the new build to the test server",
            "Restart the board from the page menu", "restart the board so it loads the new prompt",
            "Publish the package 0.1.0", "Delete the leftover branch", "Run the migration on the test database",
            "Install the new dependency", "Give me the API key for the service", "Log in to GitHub in the open window"]


class AnyRequest(unittest.TestCase):
    def test_a_request_with_no_buttons_is_caught(self):
        for r in REQUESTS:
            with self.subTest(r):
                self.assertTrue(any("no OPTION lines" in p for p in problems(report(r))), r)

    def test_a_request_with_a_button_that_does_it_passes(self):
        ok = {"Merge PR #412 into main": "Merge PR 412 | Merge PR #412 into main with a merge commit and report",
              "Push the branch and open the pull request": "Push and open PR | Push the branch and open the pull request",
              "Deploy the images to staging": "Deploy to staging | Deploy the images to staging and check health",
              "Restart the board from the page menu": "I restarted it, check | I restarted the board; check the fix is live",
              "Publish the package 0.1.0": "Publish 0.1.0 | Publish the package 0.1.0",
              "Delete the leftover branch": "Delete the branch | Delete the leftover branch I made"}
        for r, o in ok.items():
            with self.subTest(r):
                self.assertEqual(problems(report(r, o, "Not now | Not now; report as is")), [], r)

    def test_a_request_whose_buttons_do_something_else_is_caught(self):
        for r in ("merge PR 412 into main", "Push the branch", "Deploy to staging", "Restart the board from the page menu"):
            with self.subTest(r):
                found = problems(report(r, "Run a review | Run an independent review", "Open the chat | open it"))
                self.assertTrue(any("no OPTION button does that" in p for p in found), (r, found))

    def test_two_steps_need_both(self):
        found = problems(report("Merge PR 12 and deploy it", "Merge PR 12 | Merge PR 12"))
        self.assertTrue(any("deploy" in p for p in found), found)
        self.assertEqual(problems(report("Merge PR 12 and deploy it", "Merge and deploy | Merge PR 12, then deploy it")), [])

    def test_an_approval_is_answered_by_the_step_or_a_yes_or_no(self):
        self.assertEqual(problems(report("Approve PR 12", "Merge PR 12 | Merge PR 12")), [])
        self.assertEqual(problems(report("Approve the plan", "Yes, go ahead | Go ahead with the plan", "No, not now | Do not do the plan now")), [])
        self.assertTrue(problems(report("Approve the plan", "Run a review | review")))

    def test_an_approval_is_not_answered_by_words_that_only_start_with_yes_or_no(self):
        # "no" in "notes", "yes" in "yesterday", "later" in "latertime": a whole word is needed to answer
        for label in ("Take notes | Take notes on the plan", "Yesterday's log | Show yesterday's log",
                      "Nothing more | Nothing more to do here", "Noted | Noted"):
            with self.subTest(label):
                found = problems(report("Approve the plan", label))
                self.assertTrue(any("approve" in p for p in found), (label, found))

    def test_a_whole_word_answer_still_answers_an_approval(self):
        for label in ("No | No, do not do the plan", "Yes | Yes, do the plan", "Later | Later, report as is",
                      "Merging it | Merge it as planned", "Allowed | Allow the plan"):
            with self.subTest(label):
                found = problems(report("Approve the plan", label))
                self.assertFalse(any("approve" in p for p in found), (label, found))

    def test_a_button_in_other_words_for_the_step_answers_the_request(self):
        said = {"Merge PR 12 into main": "Land PR 12 | Land PR 12 on main and report",
                "Deploy to staging": "Ship it to staging | Ship the build to staging and check health",
                "Restart the board from the page menu": "I rebooted it, check | I rebooted the board; check the fix is live",
                "Delete the leftover branch": "Clean up the branch | Clean up the leftover branch I made",
                "Remove the scratch folder": "Delete it | Delete the scratch folder you made",
                "Publish the package 0.1.0": "Release 0.1.0 | Release the package 0.1.0",
                "Install the new dependency": "Add the dependency | Add the dependency and run the tests",
                "Push the branch": "Upload the branch | Upload the branch to origin"}
        for need, option in said.items():
            with self.subTest(need):
                self.assertEqual(problems(report(need, option)), [], need)

    def test_a_button_for_another_step_still_does_not_answer(self):
        for need, option in (("Merge PR 12 into main", "Ship it | Ship the build"), ("Restart the board", "Delete it | Delete the branch"),
                             ("Delete the branch", "Land it | Land PR 12")):
            with self.subTest(need):
                self.assertTrue(any("no OPTION button does that" in p for p in problems(report(need, option))), need)

    def test_a_synonym_inside_another_word_answers_nothing(self):
        # "land" in "island", "ship" in "relationship", "drop" in "dropdown", "tag" in "tagline", "clean" in "cleaner"
        said = {"Merge PR 12 into main": "Island notes | Notes about the island",
                "Deploy to staging": "Check the relationship | Check the relationship of the two services",
                "Delete the leftover branch": "Open the dropdown | Open the dropdown menu",
                "Publish the package 0.1.0": "Fix the tagline | Fix the tagline text",
                "Remove the scratch folder": "Use the cleaner | Use the cleaner tool",
                "Restart the board": "Read the overloaded notes | Read the overloaded notes",
                "Push the branch": "Check the upstream | Check the upstream notes"}
        for need, option in said.items():
            with self.subTest(need):
                found = problems(report(need, option))
                self.assertTrue(any("no OPTION button does that" in p for p in found), (need, found))

    def test_the_stem_of_the_step_itself_starts_at_a_word(self):
        # "emerge" holds "merg", "unpushed" holds "push": neither is the step
        for need, option in (("Merge PR 12 into main", "Emergency stop | Emergency stop of the build"),
                             ("Push the branch", "Show unpushed commits | Show the unpushed commits")):
            with self.subTest(need):
                self.assertTrue(any("no OPTION button does that" in p for p in problems(report(need, option))), need)

    def test_a_step_only_the_user_decides_is_never_decided_for_them(self):
        needs = "Merge PR 12 into main?"
        a = report(needs, "Merge PR 12 | Merge PR 12", "Not now | Not now")
        found = clearcheck.problems(textrules.parse_summary(a), a, [needs, needs])
        self.assertEqual(len(found), 1, found)
        self.assertIn("only they decide", found[0])
        self.assertIn("do not decide it for them", found[0])
        self.assertNotIn("decide it yourself", found[0])

    def test_a_question_the_agent_may_decide_is_still_decided_by_the_agent(self):
        needs = "Which name should I give the helper?"
        a = report(needs, "parse_all | Name it parse_all", "keep | Keep the old name")
        found = clearcheck.problems(textrules.parse_summary(a), a, [needs, needs])
        self.assertEqual(len(found), 1, found)
        self.assertIn("decide it yourself", found[0])

    def test_a_question_asked_only_once_or_twice_is_left_alone(self):
        needs = "Merge PR 12 into main?"
        a = report(needs, "Merge PR 12 | Merge PR 12", "Not now | Not now")
        self.assertEqual(clearcheck.problems(textrules.parse_summary(a), a, [needs]), [])

    def test_nothing_to_ask_needs_nothing(self):
        for n in ("nothing", "Nothing right now", "none", "-"):
            self.assertEqual(problems(report(n)), [], n)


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
