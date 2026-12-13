"""The engine table (board/engines/caps.py): the one place that says what each agent CLI can do, and the ratchet that
keeps engine names out of the rest of the code. Run:  python -I tests\test_engine_table.py
"""
import os
import pathlib
import re
import sys
import tempfile
import unittest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-engines-test-")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, continuity, engines, reviews, runs, steer, threads

# Engine names written as string literals outside board/engines/, in the board's modules and runner programs. Every step
# of the migration (docs/repository-structure.md) lowers it; it never goes up. A new engine is a file in board/engines/
# and a row in caps.py, not a new comparison elsewhere: ask the capability (caps(x).paid), not the name.
LITERALS = re.compile(r"""["'](claude|codex|pi|antigravity|agy)["']""")
OUTSIDE = ("steer_runner.py", "codex_runner.py", "cloud_runner.py", "pi_gate.py", "policy_hook.py", "perm_mcp.py")
MAX_LITERALS = 187


class Table(unittest.TestCase):
    def test_every_engine_has_a_row_and_a_sid_field_unless_it_is_not_a_thread_engine(self):
        for name, c in engines.CAPS.items():
            self.assertEqual(c.name, name)
            self.assertEqual(bool(c.sid_field), c.work, name)

    def test_the_lists_the_board_used_to_keep_come_from_the_table(self):
        self.assertEqual(agents.ENGINES, ("claude", "codex", "pi", "antigravity"))
        self.assertEqual(agents.WORK_ONLY, ("pi", "antigravity"))
        self.assertEqual(continuity.PAID, ("pi", "antigravity"))
        self.assertEqual(continuity.READ_ONLY_ENGINES, ("claude", "codex", "pi", "antigravity"))
        self.assertEqual(reviews.REVIEW_ENGINES, ("claude", "codex", "pi"))
        self.assertEqual(runs.COMPACT_ENGINES, ("claude", "codex", "pi"))
        self.assertEqual(threads.ENGINE_SID, {"claude": "ccid", "codex": "codex_sid", "pi": "pi_sid", "antigravity": "agy_sid"})
        self.assertEqual(continuity.SIDS, threads.ENGINE_SID)

    def test_a_cloud_session_spends_the_claude_account_and_takes_no_message(self):
        c = engines.caps("cloud")
        self.assertEqual(c.account, "claude")
        self.assertFalse(c.steerable or c.work or c.read_only)

    def test_engine_of_reads_the_thread(self):
        self.assertEqual(engines.engine_of({}), "claude")
        self.assertEqual(engines.engine_of({"engine": "codex"}), "codex")
        self.assertEqual(engines.engine_of({"engine": "antigravity"}), "antigravity")
        self.assertEqual(engines.engine_of({"engine": "cloud"}), "claude")      # not a thread engine
        self.assertEqual(engines.engine_of({"engine": "nonsense"}), "claude")
        self.assertEqual(steer.engine_of({"engine": "pi"}), "pi")

    def test_a_steerable_engine_names_the_program_that_drives_it(self):
        for c in engines.CAPS.values():
            self.assertEqual(bool(c.runner), c.steerable or c.name == "cloud", c.name)
        for c in engines.CAPS.values():
            if c.runner:
                self.assertTrue((HERE / c.runner).is_file(), c.runner)

    def test_an_engine_without_a_driver_says_so(self):
        with self.assertRaises(KeyError):
            engines.get("nonsense")


class Ratchet(unittest.TestCase):
    def test_engine_names_stay_out_of_the_rest_of_the_code(self):
        files = [*(HERE / "board").glob("*.py"), *(HERE / n for n in OUTSIDE)]
        count = sum(len(LITERALS.findall(f.read_text(encoding="utf-8"))) for f in files)
        self.assertLessEqual(count, MAX_LITERALS,
                             f"{count} engine names written as strings outside board/engines/ (the limit is {MAX_LITERALS}): "
                             "ask the table (board/engines/caps.py) for the capability instead, and lower MAX_LITERALS "
                             "when you remove some")


if __name__ == "__main__":
    unittest.main()
