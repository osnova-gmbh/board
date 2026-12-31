"""An answer whose text still lists open work or asks the user is never judged complete (T16, 4 Dec)."""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-prose-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import buttons, config, status, store, summaries, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"

T16 = """Skill file now served as plain text
The change is live on example.com, the deploy and tests passed, and a live check confirmed it.
Still open: the skill's download link still reports as HTML. It downloads safely, and I left it alone.
Decision for you: should I change the download type too? I can do it next if you want.
DONE: Skill now served as text/plain; deploy and CI passed; live recheck recorded.
LEFT: Nothing for T16.
NEEDS YOU: nothing
GOAL REACHED: yes
OPTION: Close thread | Close T16; leave everything as published.
OPTION: Fix artifact type too | Make example.com label report.html as application/octet-stream."""

CLEAN = """Skill file now served as plain text
The change is live, the deploy and tests passed, and a live check confirmed it. Nothing is still open.
DONE: served as text/plain
LEFT: nothing
NEEDS YOU: nothing
GOAL REACHED: yes"""


class OpenInProse(unittest.TestCase):
    def test_done_clears_a_stale_question(self):
        t = {"status": "need", "needs": "Release now?", "lastDecision": {"kind": "ask-user", "at": store.now()}}
        self.assertTrue(status.asks_user("T9001", t))
        t["status"] = "done"
        self.assertFalse(status.asks_user("T9001", t))

    def test_t16_answer_is_caught(self):
        found = textrules.open_in_prose(T16)
        self.assertIn("Still open", found)
        self.assertIn("should I change the download type", found)

    def test_summary_and_option_lines_are_ignored(self):
        self.assertEqual(textrules.open_in_prose("LEFT: still open: x\nNEEDS YOU: should I push?\nOPTION: Do you want | y"), "")

    def test_clean_answer_and_negations_pass(self):
        self.assertEqual(textrules.open_in_prose(CLEAN), "")
        self.assertEqual(textrules.open_in_prose("No open items remain. Nothing is unresolved."), "")


T16_ASKS = """Your message ends after the colon, so what you meant didn't come through. Please write it out.
Until then I'm leaving everything as it is.
DONE: Nothing new; waiting for your explanation.
LEFT: Do the task you describe.
NEEDS YOU: Describe what the subagent test should be.
GOAL REACHED: no
OPTION: Keep as is | Keep the download as text/html and close T16."""


class OwnSummaryLines(unittest.TestCase):
    def test_needs_you_or_goal_no_blocks_complete(self):
        self.assertIn("subagent test", textrules.self_says_open(T16_ASKS))
        self.assertIn("not reached", textrules.self_says_open("All built.\nNEEDS YOU: nothing\nGOAL REACHED: no"))
        self.assertIn("Please write it out", textrules.open_in_prose(T16_ASKS))

    def test_done_answer_or_a_close_request_allows_complete(self):
        self.assertEqual(textrules.self_says_open(CLEAN), "")
        self.assertEqual(textrules.self_says_open("Done.\nNEEDS YOU: confirm it's done and move it to done\nGOAL REACHED: yes"), "")


DONE_LINES = "DONE: served as text/plain\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"


class DoneMeansNothingLeft(unittest.TestCase):
    """"Accept as done" is offered only when the agent's own closing lines say goal reached, nothing left, nothing asked."""

    def lines(self, left="nothing", needs="nothing", goal="yes"):
        return f"All built.\nDONE: built\nLEFT: {left}\nNEEDS YOU: {needs}\nGOAL REACHED: {goal}"

    def test_plain_nothing_is_finished(self):
        for left in ("nothing", "Nothing.", "None", "-", "n/a", "Nothing for T16.", "Nothing required for T16.",
                     "Nothing left in this thread", "No open items", "No further work is needed", "nothing for this task"):
            with self.subTest(left=left):
                self.assertEqual(textrules.not_finished(self.lines(left)), "")

    def test_anything_more_than_nothing_is_not_finished(self):
        for left in ("Optional: redirect the old link", "deferred by you: the paid run", "Nothing for the original task.",
                     "Nothing within the initial task.", "nothing for this question", "nothing; changes are uncommitted",
                     "Nothing; reload the page to see it.", "Nothing pushed; hosted checks and merges await your yes.",
                     "Nothing for this thread; the restart is yours", "Real use is unproven", "Uncommitted changes stay local",
                     "Later cycle: the real destination and the spend approval"):
            with self.subTest(left=left):
                self.assertEqual(textrules.not_finished(self.lines(left)), "left: " + left)

    def test_goal_and_needs_lines_count_too(self):
        self.assertEqual(textrules.not_finished(self.lines(goal="no")), "it says the goal is not reached")
        self.assertEqual(textrules.not_finished("All built.\nLEFT: nothing\nNEEDS YOU: nothing"), "it doesn't say the goal is reached")
        self.assertEqual(textrules.not_finished("All built.\nNEEDS YOU: nothing\nGOAL REACHED: yes"), "it has no LEFT line")
        self.assertEqual(textrules.not_finished(self.lines(needs="Decide whether to merge the pull request")),
                         "it asks: Decide whether to merge the pull request")
        self.assertEqual(textrules.not_finished(self.lines(needs="optional: say if you want the old link redirected")),
                         "it asks: optional: say if you want the old link redirected")
        self.assertEqual(textrules.not_finished(self.lines(needs="confirm it's done and move it to done")), "")

    def test_open_work_in_the_text_or_the_note_counts(self):
        self.assertIn("Still open", textrules.not_finished("Still open: the old link.\n" + DONE_LINES))
        self.assertIn("Still unproven", textrules.not_finished("All built.\n" + DONE_LINES, "Still unproven: real use of the build."))
        self.assertEqual(textrules.not_finished("All built.\n" + DONE_LINES, "Built and checked. Nothing is still open."), "")

    def test_a_gap_the_note_labels_is_not_done(self):
        # T65 (5 Dec) was offered as done while its note said "Not checked: …"; T13 and T14 (4 Dec) with "Still
        # unproven: …" and "Not yet tested: …". The labels are the ones the note writer has used in the board's history
        for line in ("Not checked: whether the next Codex run picks up the fix without a restart.",
                     "Not known: what wrote the broken path, so it could happen again.",
                     "Not confirmed: the report doesn't say the browser tests were re-run.",
                     "Still unproven: real use of the improved build.", "Not yet tested: a run against a changed article.",
                     "Unproven: nothing was built or run.", "Not yet proven, provable only live: the three bookings.",
                     "Also not run: mypy, because its download was denied.", "Unclear: how the worker's access was restored.",
                     "Still failing: 4 Teams messages.", "Still to do: one accepted Codex run.",
                     "Left: check the retained database records.", "Left to do: record the new version, then commit.",
                     "Not done: background processes still inherit the passwords.",
                     "Not live yet: the board still runs older code.", "Blocked: staging is missing a signing secret.",
                     "Still deferred: the live deployment.", "Still missing: the real HTTPS download link.",
                     "Still running: the full test suite.", "Next: rerun the final check with a shorter delay.",
                     "Remaining: real customer acceptance.", "Open: whether to keep the gate note somewhere.",
                     "Still open, optional: merge a repeated check.", "You decide: keep or remove the trial database.",
                     "Needs you: approve deployment of the repair.", "Decision needed: approve one more live test."):
            with self.subTest(line=line):
                self.assertEqual(textrules.not_finished("All built.\n" + DONE_LINES, "Both folders now load.\n" + line), line)

    def test_a_note_line_that_names_no_gap_is_done(self):
        # T70 (5 Dec) was kept from being done by "356 passed, 1 skipped, 0 failed", T16 would have been by a standing
        # limit. Only a known label counts, and only when it names something
        for line in ("The full test suite ran: 356 passed, 1 skipped, 0 failed.", "Unit tests: 28 passed.",
                     "Still needs your OK: merges, force-pushes and pushes to other repos.", "Still open: nothing.",
                     "Needs you: nothing right now.", "Left: nothing for this thread.", "Left untouched: your other unsaved work.",
                     "Left on disk: the old images.", "Left out: operator features.", "Kept: the template's plumbing.",
                     "Open http://127.0.0.1:56795 in your browser to pick folders.", "Under review: the official image.",
                     "Risk: a real order could be given up after repeated mailbox errors.", "Next time: use the new address.",
                     "Running: the board on port 7820.", "Done: two earlier tickets were accepted.",
                     "Optional: add a .gitignore so cache folders stay out of future saves.",
                     "Your call: add the redirect too, if you want."):
            with self.subTest(line=line):
                self.assertEqual(textrules.not_finished("All built.\n" + DONE_LINES, "Both folders now load.\n" + line), "")

    def test_the_answers_own_text_is_judged_by_outright_wordings_only(self):
        # in the board's history these wordings in a finished answer's text were innocent three times out of four; what
        # a text leaves undone or unproven is named by the note's writer, who reads all of it
        for text in ("**Tests here:** 356 passed, 1 skipped, 0 failed.", "What still needs your OK: merges and force-pushes.",
                     "It was waiting for your approval to publish the changes.", "That closes the last open point.",
                     "Still open: nothing."):
            with self.subTest(text=text):
                self.assertEqual(textrules.not_finished(text + "\n" + DONE_LINES), "")
        for text in ("Still open: the old link.", "The download type is not fixed.", "The migration is still pending.",
                     "Still unproven: real use of the build.", "Not yet tested: a changed article."):
            with self.subTest(text=text):
                self.assertEqual(textrules.not_finished(text + "\n" + DONE_LINES), text)

    def test_a_gap_that_only_mentions_a_release_stays_a_gap(self):
        answer = "Committed locally.\n" + DONE_LINES
        # the bare fact that nothing went out, and the question the note writer makes of it, don't reopen a finished
        # thread (T58, 4 Dec): the board gives the push its button
        for line in ("Not pushed yet: the work exists only on this computer.", "Not shipped: it sits on a local branch.",
                     "Your call: whether to push it now."):
            with self.subTest(line=line):
                self.assertEqual(textrules.not_finished(answer, "Saved locally.\n" + line), "")
        for line in ("Still open: the deploy check on the live server was not run.",
                     "Not checked: whether the release build starts.", "Still unproven: the merge on real data."):
            with self.subTest(line=line):
                self.assertEqual(textrules.not_finished(answer, "Saved locally.\n" + line), line)

    def test_what_the_note_writer_calls_open_becomes_the_notes_last_line(self):
        reply = ('Here it is: {"title": "Codex folder setting repaired", "subtitle": "The entry now loads.", '
                 '"summary": "Both folders now load.\\nNothing is needed from you.", '
                 '"open": "whether the next Codex run picks up the fix without a restart is not checked"}')
        note = summaries.note_from_reply(reply)
        self.assertEqual(note["title"], "Codex folder setting repaired")
        self.assertEqual(note["summary"], "Both folders now load.\nNothing is needed from you.\n"
                                          "Still open: whether the next Codex run picks up the fix without a restart is not checked.")
        self.assertEqual(textrules.not_finished("Fixed.\n" + DONE_LINES, note["summary"]),
                         "Still open: whether the next Codex run picks up the fix without a restart is not checked.")
        # nothing open: no line, and the thread can be done
        for nothing in ('""', '"nothing"', '"None."', '"Nothing right now"', "null", "[]"):
            with self.subTest(open=nothing):
                note = summaries.note_from_reply('{"title": "t", "subtitle": "s", "summary": "All tests pass.", "open": ' + nothing + "}")
                self.assertEqual(note["summary"], "All tests pass.")
                self.assertEqual(textrules.not_finished("Fixed.\n" + DONE_LINES, note["summary"]), "")
        # a writer that leaves the field out (an old reply), repeats the label, or sends a list
        self.assertEqual(summaries.note_from_reply('{"title": "t", "summary": "All tests pass."}')["summary"], "All tests pass.")
        self.assertEqual(summaries.note_from_reply('{"summary": "Built.", "open": "Still open: the live run."}')["summary"],
                         "Built.\nStill open: the live run.")
        self.assertEqual(summaries.note_from_reply('{"summary": "Built.", "open": ["the live run", "the restart"]}')["summary"],
                         "Built.\nStill open: the live run; the restart.")
        self.assertIn('"open": "..."', summaries.prompts.SUMMARY_PROMPT)

    def test_the_note_keeps_where_the_result_is(self):
        # a note that says "look at it" without saying where leaves the owner stuck
        p = summaries.prompts.SUMMARY_PROMPT
        self.assertIn("Keep what the owner needs to find, open or act on the result", p)
        self.assertIn("how to reach it", p)

    def test_only_the_agents_own_words_are_a_question(self):
        self.assertEqual(textrules.asks_user(self.lines(needs="Decide whether to merge the pull request.")),
                         "Decide whether to merge the pull request")
        # its NEEDS YOU line is its word on that: when it says nothing, the text above it asks nothing either (in the
        # board's history all four such "questions" were none)
        for text in ("Decision for you: should I push it now?", "Your decision is recorded.",
                     "That's a separate decision for you.", "It was waiting for your approval to publish the changes."):
            with self.subTest(text=text):
                self.assertEqual(textrules.asks_user(text + "\n" + DONE_LINES), "")
                self.assertEqual(textrules.asks_user(text + "\nNEEDS YOU: none"), "")
        # only an answer without that line is read for a question in its text
        self.assertIn("should I push", textrules.asks_user("Committed locally. Decision for you: should I push it now?"))
        self.assertEqual(textrules.asks_user("Committed locally. Nothing was pushed."), "")
        # optional or put-off asks, and a close request, are not questions
        self.assertEqual(textrules.asks_user(self.lines(needs="optional: say if you want the old link redirected")), "")
        self.assertEqual(textrules.asks_user(self.lines(needs="the paid run; deferred until your go-ahead")), "")
        self.assertEqual(textrules.asks_user(self.lines(needs="confirm it's done and move it to done")), "")
        self.assertEqual(textrules.asks_user(self.lines(left="the paid run, deferred by you")), "")

    def test_an_ask_the_agent_itself_dates_to_later_is_no_question_now(self):
        # T08, 4 Dec: "NEEDS YOU: Later: approve removing the old images … when satisfied" must not sit in "needs you"
        for needs in ("Later: approve removing the old images and app-0f1e2d3c4b5a when satisfied.",
                      "Later, approve the cleanup", "Approve the cleanup when you are satisfied",
                      "Say when you're ready for the cleanup", "Merge it whenever you want", "The cleanup needs your later yes",
                      "Approve the publish in a later cycle", "Approve the cleanup, no rush", "Not urgent: approve the cleanup"):
            with self.subTest(needs=needs):
                self.assertEqual(textrules.asks_user(self.lines(needs=needs)), "")
                self.assertEqual(textrules.not_finished(self.lines(needs=needs)), "it asks: " + needs, "it is not done either")
        # a question for now about a later step stays a question (T08, 16:40: the user answered it with a yes)
        for needs in ("Decide whether to roll the clean images onto the live server later",
                      "Choose: publish now or later", "Approve the later cleanup step now"):
            with self.subTest(needs=needs):
                self.assertEqual(textrules.asks_user(self.lines(needs=needs)), needs)

    def test_what_a_parked_thread_waits_for(self):
        self.assertEqual(textrules.waits_note(self.lines(left="the paid run, deferred by you"), "left: x"), "the paid run, deferred by you")
        self.assertEqual(textrules.waits_note(self.lines(needs="optional: redirect the old link?"), "it asks: y"),
                         "optional: redirect the old link?")
        self.assertEqual(textrules.waits_note(DONE_LINES, "Still open: the old link. Decision for you: should I change it?"),
                         "Still open: the old link.")
        self.assertEqual(textrules.waits_note(DONE_LINES, "Your call: do you want the cap built next?"),
                         "Your call: do you want the cap built next?")


class SummaryArrivesLate(unittest.TestCase):
    def setUp(self):
        self._state, self._log, self._save, self._can = store.state, store.log_decision, store.save_and_push, buttons.release_possible
        store.log_decision = lambda e: None
        store.save_and_push = lambda *a, **k: None                 # never the real state file
        buttons.release_possible = lambda cwd, a, s="": (False, "the repository has no git remote")
        self.logged = []
        store.log_decision = self.logged.append
        self.msg = {"id": "a1", "thread": "T9",
                    "answer": "Its type still shows as text/html; I left that alone.\n" + DONE_LINES,
                    "summary": "Still open: the download link still reports as HTML.\nDecision for you: should I change it?"}
        store.state = {"threads": {"T9": {"complete": True, "status": "need", "run": "idle", "needs": "the goal looks reached",
                                      "options": [{"label": "move to done"}, {"label": "Fix type too", "text": "fix", "rec": True}]}},
                   "messages": [self.msg]}

    def tearDown(self):
        store.state, store.log_decision, store.save_and_push, buttons.release_possible = self._state, self._log, self._save, self._can

    def test_open_work_only_the_note_names_parks_the_thread_without_a_question(self):
        # the note says something is still open, so "accept as done" goes. Its "Decision for you" is the note writer's
        # wording for an extra the agent left alone: it is not asked again (B13); the thread waits outside "needs you"
        summaries.uncomplete_if_open(self.msg)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])   # no waiting state: in needs you
        self.assertEqual(t["status"], "need")
        self.assertEqual(t["parked"]["note"], "Still open: the download link still reports as HTML.")
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]], [("Fix type too", False)])
        self.assertEqual(t["lastDecision"]["kind"], "park")
        self.assertEqual([(e["decision"], e["source"]) for e in self.logged], [("park", "summary")])

    def test_the_orchestrator_is_not_told_complete_about_it_any_more(self):
        store.state["orchEvents"] = {"sent": [], "pending": [
            {"thread": "T9", "decision": "complete", "line": "all built", "at": 1.0, "level": "digest"},
            {"thread": "T9", "decision": "ask-user", "line": "Which design?", "at": 2.0, "level": "soon"},
            {"thread": "T3", "decision": "complete", "line": "all built", "at": 3.0, "level": "digest"}]}
        summaries.uncomplete_if_open(self.msg)
        self.assertEqual([(e["thread"], e["decision"]) for e in store.state["orchEvents"]["pending"]],
                         [("T9", "ask-user"), ("T3", "complete")])

    def test_what_the_agent_itself_asks_becomes_the_question(self):
        self.msg["answer"] = ("Its type still shows as text/html.\nDONE: served as text/plain\nLEFT: the download type\n"
                              "NEEDS YOU: Choose the download type: keep text/html or switch it.\nGOAL REACHED: yes")
        summaries.uncomplete_if_open(self.msg)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        self.assertNotIn("parked", t)
        self.assertEqual(t["needs"], "Choose the download type: keep text/html or switch it")
        self.assertEqual(t["lastDecision"]["kind"], "ask-user")
        self.assertEqual([e["decision"] for e in self.logged], ["ask-user"])

    def test_something_left_parks_even_with_a_clean_note(self):
        for left in ("the paid run, deferred by you", "Optional: redirect the old link", "Nothing for the original task.",
                     "nothing; changes are uncommitted", "Two tests still fail"):
            with self.subTest(left=left):
                self.setUp()
                self.msg["answer"] = f"All built.\nDONE: built\nLEFT: {left}\nNEEDS YOU: nothing\nGOAL REACHED: yes"
                self.msg["summary"] = "Built and checked."
                summaries.uncomplete_if_open(self.msg)
                t = store.state["threads"]["T9"]
                self.assertFalse(t["complete"])
                self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])   # no waiting state: in needs you
                self.assertEqual(t["parked"]["note"], left)

    def test_an_answer_without_its_closing_lines_is_not_finished(self):
        self.msg["answer"], self.msg["summary"] = "All built and checked.\nGOAL REACHED: yes", "Built and checked."
        summaries.uncomplete_if_open(self.msg)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        self.assertIn("parked", t)

    def test_a_closed_thread_stays_closed(self):
        t = store.state["threads"]["T9"]
        t["status"] = "done"                                   # a review or probe thread that closed itself
        summaries.recheck_complete_at_start(wait=True)
        self.assertEqual(t["status"], "done")
        self.assertTrue(t["complete"])
        self.assertNotIn("parked", t)
        self.assertEqual(self.logged, [])

    def test_unproven_is_never_waved_through_as_a_push_question(self):
        self.msg["answer"] = "Committed locally. Nothing was pushed.\n" + DONE_LINES
        self.msg["summary"] = "Saved locally.\nStill unproven: the release build on the real machine."
        summaries.uncomplete_if_open(self.msg)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        self.assertEqual(t["parked"]["note"], "Still unproven: the release build on the real machine.")

    def test_startup_drops_a_stale_mark_on_a_running_thread(self):
        t = store.state["threads"]["T9"]
        t["run"] = "running"
        summaries.uncomplete_if_open(self.msg)                 # a live summary update leaves a running turn alone
        self.assertTrue(t["complete"])
        summaries.recheck_complete_at_start(wait=True)
        self.assertFalse(t["complete"])
        self.assertEqual([o["label"] for o in t["options"]], ["Fix type too"])

    def test_invented_push_question_keeps_complete(self):
        # T58, 4 Dec: the agent said nothing is needed; the summary writer made "nothing was pushed" a push question
        self.msg["answer"] = ("The retry ran and is committed locally. Nothing was pushed.\n"
                              "DONE: retry committed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
        self.msg["summary"] = "The change is saved on this computer only.\nYour call: whether to push it now. Nothing else is open."
        summaries.uncomplete_if_open(self.msg)
        self.assertTrue(store.state["threads"]["T9"]["complete"])
        summaries.recheck_complete_at_start(wait=True)
        self.assertTrue(store.state["threads"]["T9"]["complete"])
        # no remote here: a push is impossible, so the note drops the question instead of showing it without a button
        self.assertNotIn("push", self.msg["summary"])
        self.assertIn("saved on this computer only", self.msg["summary"])

    def test_invented_push_question_gets_its_button_when_a_push_is_possible(self):
        buttons.release_possible = lambda cwd, a, s="": (True, "2 local commit(s) not on the remote yet")
        self.msg["answer"] = "Committed locally. Nothing was pushed.\n" + DONE_LINES
        self.msg["summary"] = "Saved locally.\nYour call: whether to push it now."
        summaries.uncomplete_if_open(self.msg)
        buttons.match_decision_buttons("T9")
        t = store.state["threads"]["T9"]
        self.assertTrue(t["complete"])
        self.assertIn("whether to push", self.msg["summary"])
        push = [o for o in t["options"] if o["label"] == "Push"]
        self.assertEqual(len(push), 1)
        self.assertIn("explicit go-ahead for this push", push[0]["text"])

    def test_push_question_in_the_agents_own_text_still_withdraws(self):
        self.msg["answer"] = "Committed locally. Decision for you: should I push it now?\n" + DONE_LINES
        self.msg["summary"] = "Saved locally.\nYour call: whether to push it now."
        summaries.uncomplete_if_open(self.msg)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        # its NEEDS YOU line says nothing, so it is not made a question: the thread is parked, with the note's line shown
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])   # no waiting state: in needs you
        self.assertEqual(t["parked"]["note"], "Your call: whether to push it now.")

    def test_a_gap_label_in_the_note_parks_the_thread(self):
        # T65, 5 Dec, as it stood: offered as done, with a note naming what was not checked
        self.msg["answer"] = ("The codex_dirs entry now points to the experiments folder.\n" + DONE_LINES +
                              "\nOPTION: Find what wrote it | Find which code wrote the broken value and fix it, with a test."
                              "\nOPTION: Check a Codex run | Start a Codex thread and confirm it can write there.")
        self.msg["summary"] = ("Both folders now load.\nNot checked: whether the next Codex run picks up the fix without a restart.\n"
                               "Not known: what wrote the broken path, so it could happen again if saved from settings.\n"
                               "Nothing is needed from you right now.")
        summaries.uncomplete_if_open(self.msg)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])   # no waiting state: in needs you
        self.assertEqual(t["parked"]["note"], "Not checked: whether the next Codex run picks up the fix without a restart. "
                                              "Not known: what wrote the broken path, so it could happen again if saved from settings.")
        # its agent's own buttons name what is left: they replace the extras that came with "accept as done"
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]], [("Find what wrote it", False), ("Check a Codex run", False)])
        self.assertEqual([(e["decision"], e["source"]) for e in self.logged], [("park", "summary")])

    def test_a_finished_answer_with_a_test_count_keeps_complete(self):
        # T70, 5 Dec: parked for "0 failed"
        self.msg["answer"] = "Both fixes are already in the code.\n**Tests here:** 356 passed, 1 skipped, 0 failed.\n" + DONE_LINES
        self.msg["summary"] = ("Both earlier fixes are already in the board's current code.\n"
                               "The full test suite ran: 356 passed, 1 skipped, 0 failed.\nNothing is needed from you.")
        summaries.uncomplete_if_open(self.msg)
        self.assertTrue(store.state["threads"]["T9"]["complete"])
        self.assertEqual(self.logged, [])

    def test_push_question_on_the_agents_needs_line_reaches_the_user_with_its_own_buttons(self):
        self.msg["answer"] = ("Committed locally.\nDONE: retry committed\nLEFT: the push\nNEEDS YOU: Decide whether I should push it now.\n"
                              "GOAL REACHED: yes\nOPTION: Push it | Yes: push it now.\nOPTION: Keep it local | Keep it local; don't push.")
        self.msg["summary"] = "Saved locally.\nYour call: whether to push it now."
        summaries.uncomplete_if_open(self.msg)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        self.assertNotIn("parked", t)
        self.assertEqual(t["needs"], "Decide whether I should push it now")
        # the buttons answer the agent's own question, best first: not the extras that came with "accept as done"
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]], [("Push it", True), ("Keep it local", False)])

    def test_an_ask_for_later_parks(self):
        # T08, 4 Dec, as it stood when the board restarted with this check
        self.msg["answer"] = ("Live server updated; the old release is kept as rollback.\nDONE: Live server updated; backup verified.\n"
                              "LEFT: Old images and folder kept as rollback; cleanup needs your later yes.\n"
                              "NEEDS YOU: Later: approve removing the old images and app-0f1e2d3c4b5a when satisfied.\n"
                              "GOAL REACHED: yes\nOPTION: Keep rollback | Keep the old images as rollback for now.\n"
                              "OPTION: Clean up old release | Yes: remove the 4 old images.")
        self.msg["summary"] = "The old release and images are kept for rollback. Removing them needs your later yes."
        store.state["threads"]["T9"]["options"] = [{"label": "Remove old images", "text": "remove them", "rec": True}]
        summaries.recheck_complete_at_start(wait=True)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])   # no waiting state: in needs you
        self.assertEqual(t["parked"]["note"], "Old images and folder kept as rollback; cleanup needs your later yes.")
        # the agent's own buttons replace the one that came with "accept as done"; a parked thread recommends none,
        # so removing the rollback is never the recommended button
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]],
                         [("Keep rollback", False), ("Clean up old release", False)])
        self.assertEqual([e["decision"] for e in self.logged], ["park"])

    def test_clean_summary_keeps_complete(self):
        self.msg["summary"] = "Served as plain text; deploy and live check passed."
        summaries.uncomplete_if_open(self.msg)
        self.assertTrue(store.state["threads"]["T9"]["complete"])

    def test_a_compacted_conversation_is_judged_by_its_last_real_answer(self):
        # "compact the conversation" leaves a line of the board's own after the agent's answer: it is no answer
        self.msg["answer"], self.msg["summary"] = "All built.\n" + DONE_LINES, "Built and checked."
        store.state["messages"].append({"id": "c1", "thread": "T9", "compact": True, "state": "answered", "text": "compact the conversation",
                                        "answer": "compacted: the conversation was shortened; the agent goes on from its summary."})
        summaries.recheck_complete_at_start(wait=True)
        t = store.state["threads"]["T9"]
        self.assertTrue(t["complete"], "a finished thread stays offered as done after a compact")
        self.assertNotIn("parked", t)
        self.assertEqual(self.logged, [])


def lines(left="nothing", needs="nothing", goal="yes", text="All built."):
    return f"{text}\nDONE: built\nLEFT: {left}\nNEEDS YOU: {needs}\nGOAL REACHED: {goal}"


class MadeUpQuestionsAtStart(unittest.TestCase):
    """Before a thread could be parked, the board made up a question when an answer was not finished ("Not finished
    yet: … What should happen with that?", or a sentence of the answer shown as if it asked). Rows that still show
    one are judged again at start: they ask what their agent asks now, else they are parked."""
    OLD = " · the board kept this for you: "

    def setUp(self):
        self._state, self._log, self._save, self._can = store.state, store.log_decision, store.save_and_push, buttons.release_possible
        store.save_and_push = lambda *a, **k: None                 # never the real state file
        buttons.release_possible = lambda cwd, a, s="": (False, "the repository has no git remote")
        self.logged = []
        store.log_decision = self.logged.append
        store.state = {"threads": {}, "messages": []}
        store.procs.clear()

    def tearDown(self):
        store.state, store.log_decision, store.save_and_push, buttons.release_possible = self._state, self._log, self._save, self._can

    def thread(self, tid, needs, answer, marker="", note="Built.", **more):
        t = {"status": "need", "run": "idle", "needs": needs, "complete": False,
             "options": [{"label": "Add the cap", "text": "add it", "rec": True}, {"label": "Move to done", "text": "close", "rec": False}],
             "lastDecision": {"kind": "ask-user", "words": "asks you", "source": "engine", "reason": "all parts are built" + marker}, **more}
        store.state["threads"][tid] = t
        msg = {"id": "m-" + tid, "thread": tid, "state": "answered", "answer": answer, "summary": note}
        store.state["messages"].append(msg)
        return t

    def test_a_sentence_of_the_answer_shown_as_a_question_is_parked(self):
        # T12, 4 Dec: "Your decision is recorded." sat in "needs you"
        t = self.thread("T12", "Your decision is recorded. Agents keep running under your Windows account.",
                        lines(left="Optional: board-wide engine spend cap", text="Your decision is recorded."),
                        self.OLD + "its answer still lists something open or asks you", escalated={"reason": "x"})
        summaries.recheck_complete_at_start(wait=True)
        self.assertTrue(t["needs"].startswith("Not finished: "), t["needs"])   # no waiting state: in needs you
        self.assertEqual(t["parked"]["note"], "Optional: board-wide engine spend cap")
        self.assertEqual(t["status"], "need")
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]], [("Add the cap", False)])
        self.assertEqual(t["lastDecision"]["kind"], "park")
        self.assertNotIn("escalated", t)
        self.assertEqual([(e["thread"], e["decision"], e["source"]) for e in self.logged], [("T12", "park", "summary")])
        self.assertTrue(self.logged[0]["reason"].startswith("made-up question withdrawn: left: Optional"))

    def test_not_finished_yet_and_a_note_sentence_are_parked_and_a_snooze_stays(self):
        # T10 (3 Dec, compacted afterwards) and T70 (4 Dec, snoozed)
        t10 = self.thread("T10", "Not finished yet: Customer decisions and handoff review. What should happen with that?",
                          lines(left="Customer decisions and handoff review."), snoozeUntil="2099-01-01T00:00:00Z")
        t10["lastDecision"] = {"kind": "complete", "reason": "all 22 rules are covered", "source": "engine"}
        store.state["messages"].append({"id": "c1", "thread": "T10", "compact": True, "state": "answered", "text": "compact the conversation",
                                        "answer": "compacted: the conversation was shortened."})
        t70 = self.thread("T70", "17 new tests cover both sides: 245 pass, 2 fail. The board restart is still pending.",
                          lines(left="Board restart; another session's index UI tests still failing"),
                          self.OLD + "its summary still asks you", snoozeUntil="2099-01-01T00:00:00Z")
        t5 = self.thread("T5", "Not finished yet: the CLI wiring. What should happen with that?", lines(left="the CLI wiring"),
                         self.OLD + "its LEFT line still lists unfinished work")
        summaries.recheck_complete_at_start(wait=True)
        self.assertEqual((t10["needs"], t10["parked"]["note"]), ("Not finished: Customer decisions and handoff review. Start it "
                         "with a button, or move it to done if that is enough.", "Customer decisions and handoff review."))
        self.assertTrue(t70["needs"].startswith("Not finished: Board restart"), t70["needs"])
        self.assertEqual(t70["parked"]["note"], "Board restart; another session's index UI tests still failing")
        self.assertEqual((t5["needs"], t5["parked"]["note"]), ("Not finished: the CLI wiring. Start it with a button, or "
                         "move it to done if that is enough.", "the CLI wiring"))
        self.assertEqual(t10["snoozeUntil"], "2099-01-01T00:00:00Z")
        self.assertEqual(sorted(e["thread"] for e in self.logged), ["T10", "T5", "T70"])

    def test_what_the_agent_itself_asks_now_replaces_the_made_up_question(self):
        t = self.thread("T3", "Not finished yet: the download type. What should happen with that?",
                        lines(left="the download type", needs="Choose the download type: keep text/html or switch it.")
                        + "\nOPTION: Keep text/html | Keep it\nOPTION: Switch the type | Change it",
                        self.OLD + "its LEFT line still lists unfinished work")
        summaries.recheck_complete_at_start(wait=True)
        self.assertNotIn("parked", t)
        self.assertEqual(t["needs"], "Choose the download type: keep text/html or switch it")
        self.assertEqual([(o["label"], o["rec"]) for o in t["options"]], [("Keep text/html", True), ("Switch the type", False)])
        self.assertEqual([e["decision"] for e in self.logged], ["ask-user"])

    def test_real_questions_and_threads_that_moved_on_are_left_alone(self):
        made_up = self.OLD + "its answer still lists something open or asks you"
        open_answer = lines(left="Optional: the spend cap")
        # the engine's own question, and the agent's own ask kept by the board: no made-up mark
        engine = self.thread("T1", "Buy more credits?", open_answer)
        own = self.thread("T2", "Which parser should I keep?", lines(left="the parser choice", needs="Which parser should I keep?"),
                          self.OLD + "its own summary lines say it still needs you")
        # made-up, but something happened since: a queued message, a running turn, a stopped run, a closed thread
        queued = self.thread("T4", "Your decision is recorded.", open_answer, made_up)
        store.state["messages"].append({"id": "q1", "thread": "T4", "state": "queued", "text": "add the cap"})
        running = self.thread("T6", "Your decision is recorded.", open_answer, made_up, run="running")
        stopped = self.thread("T7", "Your decision is recorded.", open_answer, made_up)
        store.state["messages"].append({"id": "s1", "thread": "T7", "state": "stopped", "text": "add the cap"})
        closed = self.thread("T8", "Your decision is recorded.", open_answer, made_up, status="done")
        # made-up, but by today's check its answer is finished: nothing here decides that it is done
        finished = self.thread("T11", "Your decision is recorded.", lines(), made_up)
        before = {tid: dict(t) for tid, t in store.state["threads"].items()}
        summaries.recheck_complete_at_start(wait=True)
        for name, t in (("T1", engine), ("T2", own), ("T4", queued), ("T6", running), ("T7", stopped), ("T8", closed), ("T11", finished)):
            with self.subTest(thread=name):
                self.assertEqual(t["needs"], before[name]["needs"])
                self.assertNotIn("parked", t)
                self.assertEqual(t["status"], before[name]["status"])
        self.assertEqual(self.logged, [])

    def test_the_note_of_a_parked_thread_without_closing_lines(self):
        self.assertEqual(textrules.waits_note("All built and checked.", "it doesn't say the goal is reached"),
                         "its last answer doesn't say the goal is reached")
        self.assertEqual(textrules.waits_note("All built.\nNEEDS YOU: nothing\nGOAL REACHED: no", "it says the goal is not reached"),
                         "its last answer says the goal is not reached")


if __name__ == "__main__":
    unittest.main()
