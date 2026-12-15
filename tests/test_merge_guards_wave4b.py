"""Wave 4B merge guards. Run with python -I tests/test_merge_guards_wave4b.py."""
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-wave4b-")
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import ciwatch, ghcalls, policy
from test_merge_losses import Repo, lines

REPO = "example/board"
HEAD = "a" * 40


class MergeLoss(unittest.TestCase):
    def test_five_line_loss_requires_exact_directive(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="board-merge-losses-"))
        r = Repo(pathlib.Path(directory).resolve())
        files = {"static__board.js": lines("old", 2), "general.py": lines("base", 2)}
        r.commit("start", **files)
        r.git("branch", "feature")
        r.commit("main additions", **{k: v + lines(k, 5) for k, v in files.items()})
        r.git("checkout", "-q", "feature")
        r.commit("edit static/board.js", other=lines("feature", 2))
        r.git("merge", "-q", "--no-edit", "-s", "ours", "main")
        directive = "INTENTIONAL-REMOVAL: static/board.js"
        for body in ("Updated board.js", "see " + directive, directive + ".bak", "INTENTIONAL-REMOVAL: board.js"):
            code, out = r.check(body=body)
            self.assertEqual(code, 1, out)
            self.assertIn("static/board.js", out)
            self.assertNotIn("general.py", out)
        self.assertEqual(r.check(body=directive), (0, ""))
        self.assertEqual(r.check(body="Updated board.js\r\n" + directive + " — replaced\r\n"), (0, ""))

    def test_read_only_git_objects_are_removed_after_failure(self) -> None:
        directories: list[pathlib.Path] = []

        def fail_check(r: Repo, **_kwargs: str) -> tuple[int, str]:
            directories.append(r.dir)
            objects = [p for p in (r.dir / ".git" / "objects").glob("??/*") if p.is_file()]
            self.assertTrue(objects)
            for obj in objects:
                obj.chmod(stat.S_IREAD)
            raise AssertionError("deliberate assertion failure")

        result = unittest.TestResult()
        with patch.object(Repo, "check", autospec=True, side_effect=fail_check):
            MergeLoss("test_five_line_loss_requires_exact_directive").run(result)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("deliberate assertion failure", result.failures[0][1])
        self.assertEqual(result.errors, [])
        self.assertEqual(len(directories), 1)
        self.assertFalse(directories[0].exists())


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
        self.main.update(state="red", failing_jobs=["lint", "tests", "ui-gate"])
        self.assertEqual(self.check(0), "green")
        self.assertIn("merge main into this branch", policy.MERGE_REFUSED[self.check(1)])
        self.jobs.pop()
        self.assertIn(self.check(0), policy.MERGE_REFUSED)
        self.jobs.append({"name": "ui-gate", "conclusion": "SKIPPED"})
        self.assertIn(self.check(0), policy.MERGE_REFUSED)
        self.jobs[-1]["conclusion"] = "FAILURE"
        self.assertEqual(self.check(0), "red")

    def test_red_main_requires_all_checks_to_pass(self):
        self.main.update(state="red", failing_jobs=["lint"])
        self.jobs[-1]["conclusion"] = "NEUTRAL"
        self.assertIn(self.check(0), policy.MERGE_REFUSED)
        self.main.update(state="unknown", failing_jobs=[])
        self.assertEqual(self.check(0), "green")

    def test_monolith_boundary_including_renames(self):
        for path in ("static/board.js", "static/board.css", "static/index.html", "board/web.py", "board/store.py", "board/payload.py"):
            self.compare["files"] = [{"filename": path}]
            self.assertEqual(self.check(10), "green")
            self.assertIn("Merge {base}", policy.MERGE_REFUSED[self.check(11)])
        self.compare["files"] = [{"filename": "new.js", "previous_filename": "static/board.js"}]
        self.assertIn(self.check(11), policy.MERGE_REFUSED)


if __name__ == "__main__":
    unittest.main()
