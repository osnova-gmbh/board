"""Main-CI cache and rerun transport checks (merge-policy cases live in test_merge_policy_git.py). Run with python -I tests/test_merge_guards_wave4b.py."""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
DATA = pathlib.Path(tempfile.mkdtemp(prefix="board-wave4b-")).resolve()
os.environ["BOARD_DATA"] = str(DATA)
unittest.addModuleCleanup(shutil.rmtree, DATA, ignore_errors=True)
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import ciwatch, ghcalls


REPO = "example/board"
HEAD = "a" * 40


class MainCI(unittest.TestCase):
    def test_cache_and_rerun(self):
        ghcalls.reset()
        self.addCleanup(ghcalls.reset)
        job = {"name": "tests (windows-latest)", "head_sha": HEAD, "conclusion": "failure"}
        with patch.object(ghcalls, "CLOCK") as clock, patch.object(ghcalls, "RUNNER") as run:
            clock.return_value = 100
            run.side_effect = lambda *args: (0, json.dumps({"check_runs": [job]}), "")
            red = {"state": "red", "failing_jobs": [job["name"]], "head_sha": HEAD}
            self.assertEqual(ciwatch.main_ci_state(REPO), red)
            self.assertEqual(ciwatch.main_ci_state(REPO), red)
            self.assertEqual(run.call_count, 1)
            for conclusion, expected in ((None, "pending"), ("success", "green")):
                clock.return_value += 20
                job["conclusion"] = conclusion
                self.assertEqual(ciwatch.main_ci_state(REPO)["state"], expected)

    def test_unavailable(self):
        ghcalls.reset()
        self.addCleanup(ghcalls.reset)
        with patch.object(ghcalls, "RUNNER", lambda *args: (1, "", "gh unavailable")):
            self.assertEqual(ciwatch.main_ci_state(REPO), {"state": "unknown", "failing_jobs": [], "head_sha": ""})


if __name__ == "__main__":
    unittest.main()
