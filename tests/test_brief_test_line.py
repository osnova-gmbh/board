"""Every brief says how to test it: the rules every thread gets and the orchestrator's prompt both carry the line."""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-brief-test-line-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, prompts
assert config.DATA == TMP / "data", "tests must never touch the real data folder"


class BriefTestLine(unittest.TestCase):
    def test_thread_rules_tell_the_thread_to_run_the_test_line_and_report_it(self):
        text = prompts.rules()
        self.assertIn('a brief has a "Test:" line', text)
        self.assertIn("Run them on your own machine", text)
        self.assertIn("put the commands and their results in the PR", text)
        self.assertIn("CI into staging is light; the full suite runs for main", text)

    def test_orchestrator_prompt_requires_a_test_line_in_every_first_message(self):
        raw = (config.HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
        text = prompts.orch_prompt(raw)
        self.assertIn('Every first_message has a "Test:" line', text)
        self.assertIn("put the commands and their results in the PR", text)
        self.assertIn("CI into staging is light, the full suite is for main", text)

    def test_thread_numbers_are_allowed_in_commits_and_prs_but_not_in_docs(self):
        text = prompts.rules()
        self.assertIn("Thread numbers (T13) are allowed in commit messages, PR titles and bodies and branch names", text)
        self.assertIn("keep them out of README files, docs and code comments", text)
        # everything else stays forbidden
        for word in ('"orchestrator"', '"agent"', '"dispatched"', "how the work was run", "names of people",
                     "private addresses", "secrets", "attribution lines"):
            self.assertIn(word, text)
        self.assertIn("Name no infrastructure provider and no real resource", text)
        self.assertIn("keep a name only where code must run it", text)


if __name__ == "__main__":
    unittest.main()
