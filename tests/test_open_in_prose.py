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
from board import buttons, config, store, summaries, textrules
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
OPTION: Fix artifact type too | Make example.com label storage-manager.html as application/octet-stream."""

CLEAN = """Skill file now served as plain text
The change is live, the deploy and tests passed, and a live check confirmed it. Nothing is still open.
DONE: served as text/plain
LEFT: nothing
NEEDS YOU: nothing
GOAL REACHED: yes"""


class OpenInProse(unittest.TestCase):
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


class SummaryArrivesLate(unittest.TestCase):
    def setUp(self):
        self._state, self._log, self._save, self._can = store.state, store.log_decision, store.save_and_push, buttons.release_possible
        store.log_decision = lambda e: None
        store.save_and_push = lambda: None                 # never the real state file
        buttons.release_possible = lambda cwd, a, s="": (False, "the repository has no git remote")
        self.msg = {"id": "a1", "thread": "T9", "answer": "Its type still shows as text/html; I left that alone.\nGOAL REACHED: yes",
                    "summary": "Still open: the download link still reports as HTML.\nDecision for you: should I change it?"}
        store.state = {"threads": {"T9": {"complete": True, "status": "need", "run": "idle", "needs": "the goal looks reached",
                                      "options": [{"label": "move to done"}, {"label": "Fix type too", "text": "fix"}]}},
                   "messages": [self.msg]}

    def tearDown(self):
        store.state, store.log_decision, store.save_and_push, buttons.release_possible = self._state, self._log, self._save, self._can

    def test_complete_is_withdrawn_when_the_summary_still_asks(self):
        summaries.uncomplete_if_open(self.msg)
        t = store.state["threads"]["T9"]
        self.assertFalse(t["complete"])
        self.assertIn("should I change it", t["needs"])
        self.assertEqual([o["label"] for o in t["options"]], ["Fix type too"])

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
        self.msg["answer"] = "Committed locally. Nothing was pushed.\nNEEDS YOU: nothing\nGOAL REACHED: yes"
        self.msg["summary"] = "Saved locally.\nYour call: whether to push it now."
        summaries.uncomplete_if_open(self.msg)
        buttons.match_decision_buttons("T9")
        t = store.state["threads"]["T9"]
        self.assertTrue(t["complete"])
        self.assertIn("whether to push", self.msg["summary"])
        push = [o for o in t["options"] if o["label"] == "Push"]
        self.assertEqual(len(push), 1)
        self.assertIn("explicit go-ahead for this push", push[0]["text"])

    def test_push_question_the_agent_asked_still_withdraws(self):
        self.msg["answer"] = ("Committed locally. Decision for you: should I push it now?\n"
                              "NEEDS YOU: nothing\nGOAL REACHED: yes")
        self.msg["summary"] = "Saved locally.\nYour call: whether to push it now."
        summaries.uncomplete_if_open(self.msg)
        self.assertFalse(store.state["threads"]["T9"]["complete"])

    def test_clean_summary_keeps_complete(self):
        self.msg["summary"] = "Served as plain text; deploy and live check passed."
        summaries.uncomplete_if_open(self.msg)
        self.assertTrue(store.state["threads"]["T9"]["complete"])


if __name__ == "__main__":
    unittest.main()
