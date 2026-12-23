"""Cross-repo pull request resolution in board/reviewgate.py.

Exercises real git remotes, real gh child processes via PATH, and isolated BOARD_DATA:
- extracting repo-qualified PR refs from GitHub URLs and owner/repo#N shorthand,
- passing -R <repo> to gh pr view and gh pr diff for cross-repo PRs instead of cwd's repo,
- preserving backward compatibility for bare PR #N / pull request #N / DONE #N against cwd,
- pending_checks and gate passing when cross-repo PRs are green even if cwd has an unrelated PR with the same number,
- delta_of and covered keeping distinct repos with identical PR numbers separate.
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cross-repo-prs-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, ghcalls, reviewgate, store

assert config.DATA == TMP / "data", "tests must never touch the real data folder"


GH_SHIM = r'''
import json
import os
import re
import subprocess
import sys

args = sys.argv[1:]
fixture_path = os.environ["FAKE_GH_FIXTURES"]
log_path = os.environ["FAKE_GH_LOG"]

repo = ""
for i, a in enumerate(args):
    if a in ("-R", "--repo") and i + 1 < len(args):
        repo = args[i + 1]
        break
    if a.startswith("--repo="):
        repo = a.split("=", 1)[1]
        break

if not repo:
    p = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True)
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", p.stdout.strip())
    if m:
        repo = m.group(1)

with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"args": args, "cwd": os.getcwd(), "repo": repo}) + "\n")

with open(fixture_path, "r", encoding="utf-8") as fh:
    data = json.load(fh)

if len(args) >= 3 and args[0] == "pr" and args[1] in ("view", "diff"):
    key = f"{repo.lower()}#{args[2]}"
    entry = data.get(key)
    if not entry:
        sys.stderr.write(f"no pull request {key}\n")
        sys.exit(1)
    if args[1] == "view":
        sys.stdout.write(json.dumps(entry["view"]))
    else:
        sys.stdout.write(entry["diff"])
    sys.exit(0)

sys.stderr.write(f"unexpected gh invocation: {args}\n")
sys.exit(1)
'''


def _install_gh_shim(bin_dir: pathlib.Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "gh_shim.py"
    script.write_text(GH_SHIM, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "gh.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        gh_bin = bin_dir / "gh"
        gh_bin.write_text(f"#!{sys.executable}\n{GH_SHIM}", encoding="utf-8")
        gh_bin.chmod(gh_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _git_repo(path: pathlib.Path, origin_repo: str) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@example.invalid"],
        ["config", "user.name", "t"],
        ["remote", "add", "origin", f"https://github.com/{origin_repo}.git"],
    ):
        subprocess.run(["git", "-c", "core.hooksPath=", *cmd], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "-c", "core.hooksPath=", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "-c", "core.hooksPath=", "commit", "-q", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def _pr_fixture(repo: str, number: int, file_path: str, head: str, rollup: list[dict], *, url_repo: str = "") -> dict:
    shown_repo = url_repo or repo
    return {
        "view": {
            "files": [{"path": file_path, "additions": 6, "deletions": 1}],
            "additions": 6,
            "deletions": 1,
            "headRefName": f"feat/pr-{number}",
            "headRefOid": head,
            "state": "MERGED",
            "url": f"https://github.com/{shown_repo}/pull/{number}",
            "statusCheckRollup": rollup,
        },
        "diff": f"diff --git a/{file_path} b/{file_path}\n+++ b/{file_path}\n@@ -1 +1,6 @@\n+value = {number}\n",
    }


class CrossRepoPrExtraction(unittest.TestCase):
    def test_extracts_repo_qualified_refs_from_urls_and_shorthand(self):
        ans_urls = (
            "Merged https://github.com/osnova-gmbh/cogit-library/pull/122 and "
            "https://github.com/osnova-gmbh/cogit-cli/pull/56/files.\n"
            "DONE: merged and verified"
        )
        self.assertEqual(
            reviewgate.latest_pr_refs([ans_urls]),
            [("osnova-gmbh/cogit-library", "122"), ("osnova-gmbh/cogit-cli", "56")],
        )
        self.assertEqual(
            reviewgate.latest_prs([ans_urls]),
            ["osnova-gmbh/cogit-library#122", "osnova-gmbh/cogit-cli#56"],
        )
        self.assertEqual(reviewgate.latest_pr([ans_urls]), "osnova-gmbh/cogit-library#122")

        ans_shorthand = "DONE: osnova-gmbh/cogit-library#122 and osnova-gmbh/cogit-cli#56 merged\nLEFT: nothing"
        self.assertEqual(
            reviewgate.latest_pr_refs([ans_shorthand]),
            [("osnova-gmbh/cogit-library", "122"), ("osnova-gmbh/cogit-cli", "56")],
        )
        self.assertEqual(
            reviewgate.latest_prs([ans_shorthand]),
            ["osnova-gmbh/cogit-library#122", "osnova-gmbh/cogit-cli#56"],
        )

    def test_deduplicates_mixed_url_shorthand_and_bare_refs_for_same_pr(self):
        ans = (
            "Opened PR #56 (https://github.com/osnova-gmbh/cogit-cli/pull/56) and "
            "[osnova-gmbh/cogit-cli#56](https://github.com/osnova-gmbh/cogit-cli/pull/56#issuecomment-1).\n"
            "Also https://github.com/osnova-gmbh/cogit-library/pull/122 (PR #122).\n"
            "DONE: merged #122 and #56"
        )
        self.assertEqual(
            reviewgate.latest_pr_refs([ans]),
            [("osnova-gmbh/cogit-library", "122"), ("osnova-gmbh/cogit-cli", "56")],
        )

    def test_followup_bare_ref_resolves_to_earlier_unambiguous_repo(self):
        answers = [
            "Opened https://github.com/osnova-gmbh/cogit-cli/pull/56.",
            "CI finished.\nDONE: PR #56 is green",
        ]
        self.assertEqual(reviewgate.latest_pr_refs(answers), [("osnova-gmbh/cogit-cli", "56")])
        self.assertEqual(reviewgate.latest_prs(answers), ["osnova-gmbh/cogit-cli#56"])

    def test_keeps_identical_pr_numbers_across_different_repos_distinct(self):
        ans = (
            "Merged https://github.com/osnova-gmbh/cogit-core/pull/56 and "
            "https://github.com/osnova-gmbh/cogit-cli/pull/56."
        )
        self.assertEqual(
            reviewgate.latest_pr_refs([ans]),
            [("osnova-gmbh/cogit-core", "56"), ("osnova-gmbh/cogit-cli", "56")],
        )
        self.assertEqual(
            reviewgate.latest_prs([ans]),
            ["osnova-gmbh/cogit-core#56", "osnova-gmbh/cogit-cli#56"],
        )

    def test_bare_refs_remain_backward_compatible_and_ignore_non_pr_urls(self):
        self.assertEqual(reviewgate.latest_prs(["Opened PR #12."]), ["12"])
        self.assertEqual(reviewgate.latest_pr(["Opened pull request #7."]), "7")
        self.assertEqual(reviewgate.latest_prs(["DONE: #7 and #9 merged"]), ["7", "9"])
        self.assertEqual(
            reviewgate.latest_prs(["See https://github.com/osnova-gmbh/board/issues/99 and https://example.com/a/b#12."]),
            [],
        )


class CrossRepoPrResolution(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        ghcalls.reset()
        self.case_dir = pathlib.Path(tempfile.mkdtemp(prefix="case-", dir=TMP))
        self.repo = _git_repo(self.case_dir / "cogit-core-integration", "osnova-gmbh/cogit-core")
        self.bin_dir = self.case_dir / "bin"
        _install_gh_shim(self.bin_dir)
        self.fixtures_path = self.case_dir / "fixtures.json"
        self.log_path = self.case_dir / "gh.jsonl"

        green = [{"__typename": "CheckRun", "name": "tests", "conclusion": "SUCCESS"}]
        fixtures = {
            "osnova-gmbh/cogit-core#56": _pr_fixture("osnova-gmbh/cogit-core", 56, "legacy.py", "a" * 40, []),
            "osnova-gmbh/cogit-core#12": _pr_fixture("osnova-gmbh/cogit-core", 12, "core/app.py", "b" * 40, green),
            "osnova-gmbh/cogit-library#122": _pr_fixture("osnova-gmbh/cogit-library", 122, "lib/core.py", "c" * 40, green),
            "osnova-gmbh/cogit-cli#56": _pr_fixture("osnova-gmbh/cogit-cli", 56, "cli/main.py", "d" * 40, green),
            "osnova-gmbh/cogit-cli#77": _pr_fixture(
                "osnova-gmbh/cogit-cli", 77, "cli/pending.py", "e" * 40, [{"__typename": "CheckRun", "name": "tests", "status": "IN_PROGRESS"}]
            ),
            "osnova-gmbh/cogit-cli#99": _pr_fixture(
                "osnova-gmbh/cogit-cli", 99, "wrong.py", "f" * 40, green, url_repo="osnova-gmbh/cogit-core"
            ),
        }
        self.fixtures_path.write_text(json.dumps(fixtures), encoding="utf-8")

        self._old_env = {k: os.environ.get(k) for k in ("PATH", "FAKE_GH_FIXTURES", "FAKE_GH_LOG")}
        os.environ["PATH"] = str(self.bin_dir) + os.pathsep + (self._old_env["PATH"] or "")
        os.environ["FAKE_GH_FIXTURES"] = str(self.fixtures_path)
        os.environ["FAKE_GH_LOG"] = str(self.log_path)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        ghcalls.reset()

    def _gh_log(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _seed_thread(self, answer: str, tid: str = "T1") -> dict:
        t = {"id": tid, "title": "cross-repo integration", "cwd": str(self.repo), "status": "working", "run": "idle"}
        store.state["threads"][tid] = t
        store.state["messages"].append(
            {"id": f"m-{tid}", "thread": tid, "text": "ship both PRs", "state": "answered", "answer": answer}
        )
        return t

    def test_pr_diff_passes_explicit_repo_and_rejects_mismatched_repo(self):
        diff = reviewgate.pr_diff(str(self.repo), "56", repo="osnova-gmbh/cogit-cli")
        self.assertEqual(diff["repo"], "osnova-gmbh/cogit-cli")
        self.assertEqual(diff["pr"], "56")
        self.assertEqual(diff["ci"], "green")
        self.assertEqual(diff["paths"], ["cli/main.py"])
        self.assertEqual(diff["where"], "PR #56 (osnova-gmbh/cogit-cli)")

        calls = self._gh_log()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["args"][:5], ["pr", "view", "56", "-R", "osnova-gmbh/cogit-cli"])
        self.assertEqual(calls[1]["args"], ["pr", "diff", "56", "-R", "osnova-gmbh/cogit-cli"])

        # Also accepts owner/repo#N directly.
        diff_from_slug = reviewgate.pr_diff(str(self.repo), "osnova-gmbh/cogit-library#122")
        self.assertEqual(diff_from_slug["repo"], "osnova-gmbh/cogit-library")
        self.assertEqual(diff_from_slug["paths"], ["lib/core.py"])

        # Never misattributes a mismatched repo response to an explicit cross-repo query.
        self.assertEqual(reviewgate.pr_diff(str(self.repo), "99", repo="osnova-gmbh/cogit-cli"), {})

    def test_work_of_and_pending_checks_pass_for_green_cross_repo_prs(self):
        t = self._seed_thread(
            "Shipped https://github.com/osnova-gmbh/cogit-library/pull/122 and "
            "https://github.com/osnova-gmbh/cogit-cli/pull/56.\n"
            "DONE: osnova-gmbh/cogit-library#122 and osnova-gmbh/cogit-cli#56 merged\n"
            "LEFT: nothing\nGOAL REACHED: yes"
        )
        w = reviewgate.work_of("T1", t)
        self.assertEqual(w["ci"], "green")
        self.assertEqual(sorted(w["paths"]), ["cli/main.py", "lib/core.py"])
        self.assertEqual(w["where"], "PR #122 (osnova-gmbh/cogit-library), PR #56 (osnova-gmbh/cogit-cli)")

        calls = self._gh_log()
        repos_queried = {c["repo"] for c in calls}
        self.assertEqual(repos_queried, {"osnova-gmbh/cogit-library", "osnova-gmbh/cogit-cli"})
        self.assertTrue(all("-R" in c["args"] for c in calls), calls)

        a = reviewgate.assess("T1", t, w)
        self.assertTrue(a["green"])
        self.assertFalse(reviewgate.pending_checks(a))
        self.assertEqual(set(reviewgate.gate("T1", t)), {"assessment"})

    def test_pending_checks_still_blocks_when_a_cross_repo_pr_is_not_green(self):
        t = self._seed_thread(
            "Opened https://github.com/osnova-gmbh/cogit-library/pull/122 and "
            "https://github.com/osnova-gmbh/cogit-cli/pull/77.\n"
            "DONE: merged"
        )
        a = reviewgate.assess("T1", t)
        self.assertEqual(a["measure"]["ci"], "pending")
        self.assertFalse(a["green"])
        self.assertTrue(reviewgate.pending_checks(a))

    def test_bare_pr_ref_defaults_to_cwd_repo_without_dash_r(self):
        t = self._seed_thread("Opened PR #12.\nDONE: PR #12 merged\nLEFT: nothing\nGOAL REACHED: yes")
        w = reviewgate.work_of("T1", t)
        self.assertEqual(w["repo"], "osnova-gmbh/cogit-core")
        self.assertEqual(w["pr"], "12")
        self.assertEqual(w["where"], "PR #12")
        self.assertEqual(w["ci"], "green")

        calls = self._gh_log()
        self.assertEqual(len(calls), 2)
        self.assertNotIn("-R", calls[0]["args"])
        self.assertNotIn("-R", calls[1]["args"])
        self.assertEqual(calls[0]["repo"], "osnova-gmbh/cogit-core")

        a = reviewgate.assess("T1", t, w)
        self.assertTrue(a["green"])
        self.assertFalse(reviewgate.pending_checks(a))

    def test_delta_of_and_covered_handle_cross_repo_prs_with_same_number(self):
        seen = {
            "sig": "m:old",
            "src": [
                {"kind": "pr", "pr": "56", "repo": "osnova-gmbh/cogit-core", "head": "1" * 40},
                {"kind": "pr", "pr": "56", "repo": "osnova-gmbh/cogit-cli", "head": "2" * 40},
            ],
        }
        cur = {
            "files": 2,
            "sig": "m:new",
            "parts": [
                {
                    "files": 1, "lines": 5, "paths": ["legacy.py"], "per_file": {"legacy.py": 5},
                    "added_by": {"legacy.py": "x = 1"},
                    "src": [{"kind": "pr", "pr": "56", "repo": "osnova-gmbh/cogit-core", "head": "1" * 40}],
                },
                {
                    "files": 1, "lines": 3, "paths": ["cli/main.py"], "per_file": {"cli/main.py": 3},
                    "added_by": {"cli/main.py": "y = 2"},
                    "src": [{"kind": "pr", "pr": "56", "repo": "osnova-gmbh/cogit-cli", "head": "3" * 40}],
                },
            ],
        }
        compared: list[tuple[str, str, str]] = []

        def fake_compare(repo: str, a: str, b: str) -> dict:
            compared.append((repo, a, b))
            return {"files": 1, "lines": 2, "paths": ["cli/main.py"], "per_file": {"cli/main.py": 2}, "text": "+y = 2"}

        dl = reviewgate.delta_of(seen, cur, compare=fake_compare)
        self.assertIsNotNone(dl)
        assert dl is not None
        self.assertEqual(compared, [("osnova-gmbh/cogit-cli", "2" * 40, "3" * 40)])
        self.assertEqual(dl["paths"], ["cli/main.py"])

        # covered() never treats a repo-qualified PR where string as a shared worktree.
        store.state["threads"]["T1"] = {
            "id": "T1",
            "reviewOk": {"quality": {"where": "PR #56 (osnova-gmbh/cogit-cli)", "sig": "pr:" + "d" * 40}},
        }
        self.assertEqual(
            reviewgate.covered("T2", "quality", {"where": "PR #56 (osnova-gmbh/cogit-cli)", "sig": "pr:" + "d" * 40}),
            "",
        )


if __name__ == "__main__":
    unittest.main()
