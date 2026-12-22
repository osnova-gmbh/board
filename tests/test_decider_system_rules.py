"""The decider's short system prompt carries the three safety rules, stays short, and the step check's prompt stays as it was."""
import os
import pathlib
import sys
import tempfile
import unittest

os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-decider-rules-"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from board.engines import claude




class DeciderSystemRules(unittest.TestCase):
    def system(self, step=False):
        a = claude.Claude().decider_args("m", "low", step=step)
        return a[a.index("--system-prompt") + 1]

    def test_rules_are_in_every_decision_call_three_times_over(self):
        for _ in range(3):                       # the same prompt every replay: nothing varies, cost stays
            s = self.system()
            self.assertEqual(s, claude.DECIDER_SYSTEM)
            self.assertIn("Never send work into a customer system", s)
            self.assertIn("Never route around a refusal", s)
            self.assertIn("State only facts", s)
            self.assertIn("Read, Grep and Glob", s)
            self.assertNotIn("You are", s)       # no role: a role moved answers before (20 Dec)

    def test_prompt_stays_short_so_cost_stays(self):
        self.assertLess(len(claude.DECIDER_SYSTEM), 600)
        self.assertEqual(self.system(step=True), claude.ANSWER_ONLY)


if __name__ == "__main__":
    unittest.main()
