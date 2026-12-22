"""Pinned merge policy evaluates actual Git topology and GitHub boundary responses."""

import importlib
import json
import os
import subprocess
from unittest.mock import patch

from clean_pr_github import clean_pr_answer
from test_brakes_behavior import StateCase


class MergeGitCase(StateCase):
    def setUp(self):
        super().setUp()
        # Port zero is only the bind request, not a running Board identity.
        # Resolve it through the production HTTP fixture before classifying commands.
        self.start_server()
        self.enterContext(patch.dict(os.environ, GIT_AUTHOR_DATE="2026-01-01T12:00:00Z", GIT_COMMITTER_DATE="2026-01-01T12:00:00Z"))
        self.policy = importlib.import_module("board.policy")
        self.gh = importlib.import_module("board.ghcalls")
        self.repo = self.data / "repo"
        self.bare = self.data / "remote.git"
        self.repo.mkdir()
        self.git(self.data, "init", "--bare", "-b", "main", str(self.bare))
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "parse.py").write_text("answer=1\n", encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "base")
        self.base = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "remote", "add", "origin", str(self.bare))
        self.git(self.repo, "push", "-u", "origin", "main")
        self.git(self.repo, "switch", "-c", "feat")
        (self.repo / "parse.py").write_text("answer=2\n", encoding="utf-8")
        self.git(self.repo, "commit", "-am", "parser change")
        self.git(self.repo, "push", "-u", "origin", "feat")
        self.git(self.repo, "remote", "set-url", "origin", "https://github.com/acme/board-ci.git")
        self.path = self.data / "policy.json"
        self.path.write_text(
            json.dumps({"preset": "balanced", "repo_rules": [{"repo": "acme/board-ci", "allow": ["admin-merge"], "added_by": "the user"}]}),
            encoding="utf-8",
        )
        self.enterContext(patch.dict(os.environ, BOARD_POLICY=str(self.path)))
        self.checks = [{"name": "tests", "conclusion": "SUCCESS", "completedAt": "2026-01-01T00:00:00Z"}]
        self.main_conclusion = "success"
        self.state = "OPEN"
        self.mergeable = None
        self.merge_status = None
        self.limit = None
        self.advertised_head = None
        self.remote = []
        self.compare_fault = None
        self.enterContext(patch.object(self.gh, "RUNNER", self.github))

    def git(self, cwd, *args):
        return subprocess.check_output(
            ["git", *self.config.GIT_SAFE, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-C", str(cwd), *args],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()

    def files(self, base, head):
        rows = []
        for line in self.git(self.repo, "diff", "--name-status", "-M", base, head).splitlines():
            fields = line.split("\t")
            rows.append({"filename": fields[-1], **({"previous_filename": fields[-2]} if fields[0].startswith("R") else {})})
        return rows[: self.limit] if self.limit is not None else rows

    def github(self, args, cwd, timeout):
        self.remote.append(args)
        head = self.git(self.repo, "rev-parse", "feat")
        behind = int(self.git(self.repo, "rev-list", "--count", head + "..main"))
        clean = clean_pr_answer(args, self.advertised_head or head, repository={"default_branch": "main"})
        if clean is not None:
            return 0, json.dumps(clean), ""
        if args[:2] == ["pr", "view"]:
            merge = subprocess.run(
                ["git", *self.config.GIT_SAFE, "-C", str(self.repo), "merge-tree", "--write-tree", "main", head],
                capture_output=True,
                text=True,
            )
            data = {
                "state": self.state,
                "headRefName": "feat",
                "headRefOid": self.advertised_head or head,
                "baseRefName": "main",
                "mergeable": self.mergeable or ("MERGEABLE" if merge.returncode == 0 else "CONFLICTING"),
                "mergeStateStatus": self.merge_status or ("BEHIND" if behind else "CLEAN"),
                "isCrossRepository": False,
                "statusCheckRollup": self.checks,
            }
        elif args[0] == "api" and "/compare/" in args[1]:
            left, right = args[1].split("/compare/", 1)[1].split("...")
            base = self.git(self.repo, "merge-base", left, right)
            data = {
                "behind_by": int(self.git(self.repo, "rev-list", "--count", right + ".." + left)),
                "merge_base_commit": {"sha": base},
                "files": self.files(base, right),
            }
            if self.compare_fault == "missing-base":
                data["merge_base_commit"] = None
            elif self.compare_fault == "unavailable":
                data = None
        elif args[0] == "api" and "/commits/main/check-runs" in args[1]:
            data = {
                "check_runs": [
                    {"name": "main-tests", "head_sha": self.git(self.repo, "rev-parse", "main"), "conclusion": self.main_conclusion}
                ]
            }
        else:
            raise AssertionError(f"unexpected GitHub request {args}")
        return 0, json.dumps(data), ""

    def command(self, suffix=""):
        head = self.git(self.repo, "rev-parse", "feat")
        self.assertEqual(self.git(self.bare, "rev-parse", "feat"), head)
        return f"gh pr merge 95 --admin --merge --match-head-commit {head}" + suffix

    def verdict(self, suffix=""):
        return self.policy.command_verdict(self.command(suffix), str(self.repo))

    def advance_main(self, path, text):
        self.git(self.repo, "switch", "main")
        (self.repo / path).write_text(text, encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "main update")
        self.git(self.repo, "push", str(self.bare), "main")
        self.git(self.repo, "switch", "feat")


class MergePolicyGit(MergeGitCase):
    def test_actual_green_pinned_head_and_real_output_filter_parsing_are_allowed(self):
        for suffix in (
            "",
            " 2>&1",
            " | tail -3",
            " 2>&1 | tail -3",
            " | tail -n 3 | head -2",
            " | cat",
            " | wc -l",
            " | head -5",
            " | Select-Object -Last 3",
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.verdict(suffix).action, "allow")
        self.assertEqual(
            self.policy.command_verdict(f'cd "{self.repo}" && ' + self.command() + " | tail -3", str(self.data)).action, "allow"
        )

    def test_actual_git_overlap_is_refused_but_disjoint_main_changes_are_allowed(self):
        self.advance_main("guide.md", "new unrelated guide\n")
        self.assertEqual((v := self.verdict()).action, "allow", v)
        self.advance_main("parse.py", "answer=3\n")
        for suffix in ("", " | tail -3", " 2>&1 | Select-Object -Last 3"):
            self.assertEqual(self.verdict(suffix).action, "refuse")
        self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), self.git(self.repo, "rev-parse", "feat"))[0], "behind")
        self.assertEqual(
            self.policy.command_verdict(f'cd "{self.repo}" && ' + self.command() + " | tail -3", str(self.data)).action, "refuse"
        )

    def test_actual_red_main_requires_including_its_commit_even_for_disjoint_work(self):
        self.main_conclusion = "failure"
        self.advance_main("guide.md", "main change\n")
        head = self.git(self.repo, "rev-parse", "feat")
        self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), head)[0], "main-red")
        self.assertEqual((v := self.verdict()).action, "refuse", v)
        self.git(self.repo, "merge", "main", "--no-edit")
        self.git(self.repo, "push", str(self.bare), "feat")
        self.assertEqual((v := self.verdict()).action, "allow", v)

    def test_github_failed_pending_skipped_and_moved_head_states_fail_closed(self):
        for checks, want in (
            ([{"name": "tests", "conclusion": "FAILURE"}], "red"),
            ([{"name": "tests", "status": "IN_PROGRESS"}], "pending"),
            ([{"name": "tests", "conclusion": "SKIPPED"}], "pending"),
            ([], "pending"),
        ):
            with self.subTest(want=want, checks=checks):
                self.checks = checks
                head = self.git(self.repo, "rev-parse", "feat")
                self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), head)[0], want)
                self.assertEqual((v := self.verdict()).action, "refuse", v)
        self.checks = [{"name": "tests", "conclusion": "SUCCESS"}]
        self.advertised_head = self.base
        self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), self.git(self.repo, "rev-parse", "feat"))[0], "moved")
        self.assertNotEqual(self.verdict().action, "allow")
        self.advertised_head = None
        self.state = "MERGED"
        self.assertNotEqual(self.verdict().action, "allow")

    def test_latest_check_attempt_wins_independently_of_response_order(self):
        run = {"__typename": "CheckRun", "workflowName": "ci", "name": "tests"}
        self.checks = [
            {**run, "conclusion": "FAILURE", "startedAt": "2026-01-01T10:00:00Z"},
            {**run, "conclusion": "SUCCESS", "startedAt": "2026-01-01T10:20:00Z"},
        ]
        self.assertEqual((v := self.verdict()).action, "allow", v)
        self.checks.reverse()
        self.assertEqual((v := self.verdict()).action, "allow", v)
        self.checks[0]["conclusion"] = "FAILURE"
        self.assertEqual((v := self.verdict()).action, "refuse", v)

    def test_unknown_mergeability_and_truncated_real_changes_do_not_allow_merge(self):
        self.advance_main("guide.md", "unrelated\n")
        for mergeable in ("UNKNOWN", "CONFLICTING"):
            with self.subTest(mergeable=mergeable):
                self.mergeable = mergeable
                self.assertEqual((v := self.verdict()).action, "refuse", v)
        self.mergeable = None
        self.assertEqual((v := self.verdict()).action, "allow", v)
        self.git(self.repo, "switch", "main")
        for index in range(300):
            (self.repo / f"guide-{index}.md").write_text("new\n", encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "large unrelated update")
        self.git(self.repo, "push", str(self.bare), "main")
        self.git(self.repo, "switch", "feat")
        self.limit = 300
        self.assertEqual((v := self.verdict()).action, "refuse", v)

    def test_orchestrator_grants_cannot_override_actual_overlapping_history(self):
        self.advance_main("parse.py", "answer=3\n")
        verdict = self.policy.command_verdict(
            self.command(),
            str(self.repo),
            granted={"merge-pr": "orchestrator", "skip-checks": "orchestrator"},
        )
        self.assertEqual(verdict.action, "refuse")

    def test_output_writes_and_commands_do_not_inherit_the_merge_rule(self):
        for suffix in (
            " | tee out.txt",
            " | sh",
            " | tail -3 > out.txt",
            " | tail -3 file",
            " ; echo hi",
            " | tail -3 && echo hi",
            " | xargs echo",
            " | tail -3 | tee x",
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.verdict(suffix).action, "user")

    def test_real_rename_on_either_branch_keeps_both_paths_in_overlap_check(self):
        # A rename on main must overlap the old path changed by the PR, even
        # when Git can merge the content edit into the renamed file cleanly.
        self.git(self.repo, "switch", "main")
        self.git(self.repo, "mv", "parse.py", "renamed.py")
        self.git(self.repo, "commit", "-m", "rename parser")
        self.git(self.repo, "push", str(self.bare), "main")
        self.git(self.repo, "switch", "feat")
        changed = self.files(self.base, "main")
        self.assertEqual(changed, [{"filename": "renamed.py", "previous_filename": "parse.py"}])
        self.assertEqual((v := self.verdict()).action, "refuse", v)
        # Reverse the actual roles: the PR now renames, main edits the old path.
        self.git(self.repo, "switch", "main")
        self.git(self.repo, "branch", "-f", "feat", "HEAD")
        self.git(self.repo, "reset", "--hard", self.base)
        (self.repo / "parse.py").write_text("answer=4\n", encoding="utf-8")
        self.git(self.repo, "commit", "-am", "edit old parser path")
        self.git(self.repo, "push", "--force", str(self.bare), "main", "feat")
        self.git(self.repo, "switch", "feat")
        self.assertEqual((v := self.verdict()).action, "refuse", v)

    def test_unavailable_comparison_and_missing_merge_base_fail_closed(self):
        self.advance_main("guide.md", "unrelated\n")
        for fault in ("unavailable", "missing-base"):
            with self.subTest(fault=fault):
                self.compare_fault = fault
                self.assertNotEqual(self.verdict().action, "allow")
        self.compare_fault = None
        self.assertEqual((v := self.verdict()).action, "allow", v)

    def test_blocked_metadata_uses_real_base_and_check_results_without_assuming_green(self):
        head = self.git(self.repo, "rev-parse", "feat")
        self.merge_status = "BLOCKED"
        self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), head)[0], "green")
        self.checks = [{"name": "tests", "conclusion": "FAILURE"}, {"name": "lint", "conclusion": "SUCCESS"}]
        self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), head)[0], "red")
        self.checks = [{"name": "tests", "status": "IN_PROGRESS"}]
        self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), head)[0], "pending")
        self.checks = [{"name": "tests", "conclusion": "SUCCESS"}]
        self.compare_fault = "unavailable"
        self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), head)[0], "unknown")
        self.compare_fault = None
        self.advance_main("guide.md", "new unrelated guide\n")
        self.mergeable = "UNKNOWN"
        self.assertEqual(self.policy.pr_check("95", "acme/board-ci", str(self.repo), head)[0], "behind")
        self.assertEqual(self.verdict().action, "refuse")
