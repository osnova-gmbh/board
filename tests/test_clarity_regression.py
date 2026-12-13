"""The 20 worst questions of the button research (docs/research/button-clarity.md, section 5) as a standing set.
tests/fixtures/clarity_worst20.json holds, for each: what the user saw, the rewrite that would have been clear, and what
the board's own check must catch in the original. The rewrites must pass the check; the originals it can judge must be
caught; the rest are for the prompts, and tests/real_clarity_replay.py runs those against the real note writer.
Run:  python -m pytest tests/test_clarity_regression.py -q -p no:cacheprovider
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-clarity-test-")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import clearcheck, textrules

ITEMS = json.loads((HERE / "tests" / "fixtures" / "clarity_worst20.json").read_text(encoding="utf-8"))["items"]

KINDS = {"no OPTION lines": "no-buttons", "names no object": "bare-label", "not true yet": "claim",
         "starts with the status": "status-first", "twice": "repeat3"}


def kinds(report, earlier=()):
    found = clearcheck.problems(textrules.parse_summary(report), report, list(earlier))
    return sorted({k for p in found for frag, k in KINDS.items() if frag in p})


class Worst20(unittest.TestCase):
    def test_all_twenty_are_there(self):
        self.assertEqual([i["n"] for i in ITEMS], list(range(1, 21)))
        for i in ITEMS:
            for key in ("quote", "where", "saw", "clear"):
                self.assertTrue(i[key], (i["n"], key))

    def test_the_originals_the_check_can_judge_are_caught(self):
        for i in ITEMS:
            with self.subTest(i["n"]):
                self.assertEqual(kinds(i["saw"], i["earlier_needs"]), sorted(i["expect"]), i["quote"])

    def test_at_least_three_of_the_twenty_are_caught_by_the_board_itself(self):
        self.assertGreaterEqual(sum(1 for i in ITEMS if i["expect"]), 3)

    def test_every_rewrite_passes(self):
        for i in ITEMS:
            with self.subTest(i["n"]):
                self.assertEqual(kinds(i["clear"], i["earlier_needs"][:1]), [], i["quote"])

    def test_a_rewrite_starts_with_a_result_never_a_status(self):
        for i in ITEMS:
            first = next(ln for ln in i["clear"].splitlines() if ln.strip())
            self.assertFalse(clearcheck.STATUS.match(first), (i["n"], first))

    def test_a_rewrite_that_asks_has_a_button_for_each_answer(self):
        for i in ITEMS:
            s = textrules.parse_summary(i["clear"])
            if not textrules.is_none(s.get("needs")):
                self.assertGreaterEqual(len(s["options"]), 1, i["n"])


if __name__ == "__main__":
    unittest.main()
