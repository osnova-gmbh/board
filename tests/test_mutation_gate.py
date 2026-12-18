"""Behavioral checks for scripts/mutation_gate.py and its sentinel inventory."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import mutation_gate as mg  # noqa: E402


def _git_safe() -> list[str]:
    hooks_null = "NUL" if os.name == "nt" else "/dev/null"
    return [
        "git",
        "-c", "core.fsmonitor=false",
        "-c", f"core.hooksPath={hooks_null}",
        "-c", "gpg.program=false",
        "-c", "user.name=Board Test",
        "-c", "user.email=test@example.invalid",
    ]


def _write_sample_project(root: Path, *, failing_baseline: bool = False) -> None:
    (root / "app.py").write_text(
        "def guard(ok: bool) -> str:\n"
        "    if not ok:\n"
        "        return 'denied'\n"
        "    return 'allowed'\n"
        "\n"
        "def duplicate() -> int:\n"
        "    x = 1\n"
        "    x = 1\n"
        "    return x\n",
        encoding="utf-8",
    )
    tests_dir = root / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    expected = "wrong" if failing_baseline else "denied"
    (tests_dir / "test_sample.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "import app\n"
        "\n"
        "def test_guard_blocks_false():\n"
        f"    assert app.guard(False) == {expected!r}\n"
        "\n"
        "def test_weak_check():\n"
        "    assert app.guard(True) == 'allowed'\n"
        "\n"
        "def test_skipped_check():\n"
        "    pytest.skip('unavailable')\n",
        encoding="utf-8",
    )


class MutationInventoryContract(unittest.TestCase):
    def test_all_sentinels_have_unique_sites_and_collectible_tests(self):
        self.assertGreaterEqual(len(mg.MUTATIONS), 20)
        problems = mg.validate_mutations(ROOT, mg.MUTATIONS, check_selectors=True)
        self.assertEqual(problems, [])


class MutationGateBehavior(unittest.TestCase):
    def test_validate_mutations_detects_missing_file_site_drift_duplicates_and_bad_selectors(self):
        with tempfile.TemporaryDirectory(prefix="board-mg-validate-") as td:
            root = Path(td)
            _write_sample_project(root)
            valid = [mg.Mutation("V1", "app.py", "if not ok:", "if False:", "sample.py::test_guard_blocks_false")]
            self.assertEqual(mg.validate_mutations(root, valid, check_selectors=True), [])

            broken = [
                mg.Mutation("B_MISSING_FILE", "missing.py", "a", "b", "sample.py::test_guard_blocks_false"),
                mg.Mutation("B_MISSING_SITE", "app.py", "nonexistent_line()", "pass", "sample.py::test_guard_blocks_false"),
                mg.Mutation("B_DUPLICATE", "app.py", "x = 1", "x = 2", "sample.py::test_guard_blocks_false"),
                mg.Mutation("B_NOOP", "app.py", "if not ok:", "if not ok:", "sample.py::test_guard_blocks_false"),
                mg.Mutation("B_BAD_TEST", "app.py", "if not ok:", "if False:", "sample.py::test_does_not_exist"),
            ]
            problems = mg.validate_mutations(root, broken, check_selectors=True)
            joined = "\n".join(problems)
            self.assertIn("B_MISSING_FILE", joined)
            self.assertIn("B_MISSING_SITE", joined)
            self.assertIn("found 0", joined)
            self.assertIn("B_DUPLICATE", joined)
            self.assertIn("found 2", joined)
            self.assertIn("B_NOOP", joined)
            self.assertIn("selector collection failed", joined)

    def test_evaluate_distinguishes_killed_survived_and_error(self):
        with tempfile.TemporaryDirectory(prefix="board-mg-eval-") as td:
            root = Path(td)
            _write_sample_project(root)
            killed = mg.evaluate(
                root,
                mg.Mutation("M_KILL", "app.py", "if not ok:", "if False:", "sample.py::test_guard_blocks_false"),
            )
            survived = mg.evaluate(
                root,
                mg.Mutation("M_SURVIVE", "app.py", "if not ok:", "if False:", "sample.py::test_weak_check"),
            )
            skipped_err = mg.evaluate(
                root,
                mg.Mutation("M_SKIP", "app.py", "if not ok:", "if False:", "sample.py::test_skipped_check"),
            )
            self.assertEqual(killed["status"], "KILLED")
            self.assertEqual(survived["status"], "SURVIVED")
            self.assertEqual(skipped_err["status"], "ERROR")

    def test_run_gate_writes_report_for_validation_baseline_failure_and_kill(self):
        with tempfile.TemporaryDirectory(prefix="board-mg-repo-") as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            _write_sample_project(repo, failing_baseline=False)
            git = _git_safe()
            subprocess.run([*git, "init", "-q"], cwd=repo, check=True)
            subprocess.run([*git, "add", "app.py", "tests/test_sample.py"], cwd=repo, check=True)
            subprocess.run([*git, "commit", "-q", "-m", "initial"], cwd=repo, check=True)

            good_report = Path(td) / "good.json"
            good_m = [mg.Mutation("M_GOOD", "app.py", "if not ok:", "if False:", "sample.py::test_guard_blocks_false")]
            code, payload = mg.run_gate(repo, good_m, min_kill=85, out=good_report, max_workers=1)
            self.assertEqual(code, 0)
            self.assertEqual(payload["killed"], 1)
            self.assertEqual(payload["kill_rate"], 100.0)
            self.assertEqual(json.loads(good_report.read_text(encoding="utf-8"))["results"][0]["status"], "KILLED")

            drift_report = Path(td) / "drift.json"
            drift_m = [mg.Mutation("M_DRIFT", "app.py", "not_present()", "pass", "sample.py::test_guard_blocks_false")]
            code, payload = mg.run_gate(repo, drift_m, min_kill=85, out=drift_report, max_workers=1)
            self.assertEqual(code, 1)
            saved = json.loads(drift_report.read_text(encoding="utf-8"))
            self.assertEqual(saved["killed"], 0)
            self.assertIn("M_DRIFT", saved["error"])

            _write_sample_project(repo, failing_baseline=True)
            subprocess.run([*git, "add", "tests/test_sample.py"], cwd=repo, check=True)
            subprocess.run([*git, "commit", "-q", "-m", "break baseline"], cwd=repo, check=True)
            bad_report = Path(td) / "baseline.json"
            code, payload = mg.run_gate(repo, good_m, min_kill=85, out=bad_report, max_workers=1)
            self.assertEqual(code, 1)
            saved_bad = json.loads(bad_report.read_text(encoding="utf-8"))
            self.assertEqual(saved_bad["killed"], 0)
            self.assertIn("Unmodified HEAD failed", saved_bad["error"])


if __name__ == "__main__":
    unittest.main()
