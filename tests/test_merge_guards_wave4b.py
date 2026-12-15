"""Wave 4B merge guards. Run with python -I tests/test_merge_guards_wave4b.py."""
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
from board import ciwatch, ghcalls, policy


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
        with patch.object(ghcalls, "json_call", side_effect=OSError):
            self.assertEqual(ciwatch.main_ci_state(REPO), {"state": "unknown", "failing_jobs": [], "head_sha": ""})


class MergePolicy(unittest.TestCase):
    def setUp(self):
        self.jobs = [{"name": job, "conclusion": "SUCCESS"} for job in ("lint", "tests", "ui-gate")]
        self.main = {"state": "green", "failing_jobs": [], "head_sha": "b" * 40}
        self.pr = {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main", "mergeable": "MERGEABLE",
                   "statusCheckRollup": self.jobs}
        self.compare = {"behind_by": 0, "merge_base_commit": {"sha": "b" * 40}, "files": [{"filename": "docs/a"}]}

    def check(self, behind):
        self.compare["behind_by"] = behind

        def gh(args, cwd):
            if args[0] == "pr":
                return self.pr
            return self.compare if "main..." in args[1] else {"files": [{"filename": "elsewhere"}]}

        with patch.object(ciwatch, "main_ci_state", return_value=self.main), patch.object(policy, "_gh_json", gh):
            rule = {"repo": REPO, "allow": ["admin-merge"]}
            command = f"gh pr merge 12 -R {REPO} --admin --merge --match-head-commit {HEAD}"
            with patch.object(policy, "repo_identity", return_value=REPO), patch.dict(os.environ, GH_REPO="", GH_HOST=""):
                repo, state, _ = policy._admin_merge(command, "", {"repo_rules": [rule]})
            self.assertEqual(repo, REPO)
            return state

    def test_large_disjoint_change(self):
        self.compare["files"] = [{"filename": f"docs/{i}", "changes": 500} for i in range(50)]
        self.assertEqual(self.check(200), "green")

    def test_red_main(self):
        self.main.update(state="red", failing_jobs=["tests (windows-latest)"])
        self.assertEqual(self.check(0), "green")
        self.assertEqual(self.check(1), "main-red")
        self.jobs[-1]["conclusion"] = "FAILURE"
        self.assertEqual(self.check(0), "red")
        self.jobs[-1]["conclusion"] = None
        self.assertEqual(self.check(0), "pending")

    def test_disjoint_board_change_including_rename(self):
        for file in ({"filename": "static/board.js"}, {"filename": "new.js", "previous_filename": "static/board.js"}):
            self.compare["files"] = [file]
            self.assertEqual(self.check(25), "green")


if __name__ == "__main__":
    unittest.main()
