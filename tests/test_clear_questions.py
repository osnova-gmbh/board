"""The rules for clear reports, questions and buttons (docs/research/button-clarity.md, section 6): every agent gets
them, the decision engine and the orchestrator carry their own forms, the note writer asks for the task first and a
result title, and the screens head a card with that title, never the status word.
Run:  python -m pytest tests/test_clear_questions.py -q -p no:cacheprovider
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-clear-test-")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import prompts, store, summaries


def flat(text):
    return " ".join(text.split())


class EveryAgent(unittest.TestCase):
    def setUp(self):
        self.rules = flat(prompts.rules())

    def test_the_agent_rules_carry_the_block(self):
        self.assertIn(flat(prompts.CLEAR), self.rules)

    def test_task_first_and_facts(self):
        for s in ("The first line says the task", "Say who does what", "merged? live? tested for real?",
                  "Claim no more than you proved"):
            self.assertIn(s, self.rules)

    def test_no_unexplained_names(self):
        self.assertIn("Use no name the user has not seen explained", self.rules)
        self.assertIn("a gloss of at most eight words", self.rules)

    def test_buttons_for_every_answer_and_none_untrue(self):
        for s in ('"not now" or "I\'ll do it myself"', "never states something that is not true yet",
                  "I restarted it, check", "Later, report as is", '"Merge PR 413"', '"Fix these"'):
            self.assertIn(s, self.rules)

    def test_never_ask_what_was_ordered_or_the_board_can_do(self):
        for s in ("Never ask what the user already ordered", "Never ask the user to change a setting",
                  "One question per card", "ignored twice that you or the agent may decide you decide yourself", "is never decided for them", "After \"what do you mean\""):
            self.assertIn(s, self.rules)


class Engine(unittest.TestCase):
    def test_engine_paths(self):
        engine = flat(" ".join(prompts.ENGINE_PATHS))
        for s in ("An order that covers it", "One question per card", "left unclicked twice", "is never decided"+" for them because they did not click", "'not now' and 'I'll do it myself'",
                  "No button states something that is not true yet", "Never ask the user to change a setting"):
            self.assertIn(s, engine)

    def test_numbers_run_on(self):
        nums = [ln.split(".")[0] for ln in prompts.ENGINE_PATHS if ln[:2].strip(". ").isdigit() or ln[:3].strip(". ").isdigit()]
        self.assertEqual([int(n) for n in nums], list(range(1, 17)))


class Orchestrator(unittest.TestCase):
    def test_the_prompt_file(self):
        text = flat((HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8"))
        for s in ("Writing to the user:", "starts with the task in their own words", "two decisions are two cards",
                  "never show the card a third time", "is never decided for them because they did not click", "Fix these", "Later, report as is"):
            self.assertIn(s, text)


class NoteAndScreens(unittest.TestCase):
    def test_note_writer(self):
        p = flat(prompts.SUMMARY_PROMPT)
        self.assertIn('FIRST line always starts with "Task:"', p)
        self.assertIn('Never a status label ("Goal reached", "Your call", "Review closed", "Done")', p)
        self.assertIn("Explain every name of the agent's own", p)
        self.assertIn("never word the agent's own leftover jobs as the owner's", p)

    def test_screens_head_a_card_with_the_notes_title(self):
        js = (HERE / "static" / "board.js").read_text(encoding="utf-8")
        self.assertIn('head=(m&&m.title)||t.title||t.id', js)
        self.assertNotIn('title:tag', js)


class NoteWriterIsToldTheTask(unittest.TestCase):
    def test_a_task_line_that_only_says_continue_is_dropped(self):
        def note(body):
            return summaries.note_from_reply(json.dumps({"title": "t", "subtitle": "s", "summary": body, "open": "", "buttons": []}))["summary"]
        for first in ("Task: continue", "Task: continue the work from the earlier thread (the report does not say what it was).",
                      "task: Keep going", "Task:  resume the work"):
            self.assertEqual(note(first + "\\nPR 99 is ready."), "PR 99 is ready.", first)
        self.assertEqual(note("Task: build the hourly re-list rules.\\nIt is done."),
                         "Task: build the hourly re-list rules.\nIt is done.")
        self.assertEqual(note("Task: continuous integration for the board."), "Task: continuous integration for the board.")

    def test_the_threads_first_message_goes_to_the_writer(self):
        seen = []

        class R:
            returncode, stderr = 0, ""
            stdout = json.dumps({"result": json.dumps({"title": "t", "subtitle": "s", "summary": "Task: x", "open": "", "buttons": []})})

        saved = summaries.subprocess.run
        summaries.subprocess.run = lambda *a, **kw: (seen.append(kw.get("input") or ""), R())[1]
        try:
            with store.lock:
                store.state["threads"]["T9"] = {"id": "T9", "title": "t", "cwd": ""}
                store.state["messages"] = [
                    {"id": "a", "thread": "T9", "text": "Keep cloud threads running when the laptop sleeps.", "at": "x", "state": "answered"},
                    {"id": "b", "thread": "T9", "text": "continue", "at": "y", "state": "answered", "answer": "Done.\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"}]
            summaries.summarize(store.state["messages"][1])
        finally:
            summaries.subprocess.run = saved
        self.assertTrue(seen)
        self.assertIn("The thread's task", seen[0])
        self.assertIn("Keep cloud threads running when the laptop sleeps.", seen[0])


if __name__ == "__main__":
    unittest.main()
