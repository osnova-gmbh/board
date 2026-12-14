"""Repository rules: the user's own exceptions for single repositories (policy.json "repo_rules"). In that repository,
and nowhere else, the agents take the step themselves: the command check lets exactly that command through, every
thread whose folder belongs there gets the rule in its prompt, the orchestrator sees all of them, and the user (on the
page) or the orchestrator (for the user) adds, changes and removes them.
Run:  python -I tests\\test_repo_rules.py
"""
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-repo-rules-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, policy, prompts, store, web
import policy_hook                   # the board's folder is on the path above
assert config.DATA == TMP / "data", "tests must never touch the real data folder"


def repo(name, url):
    d = TMP / name
    d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=d, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", url], cwd=d, check=True, capture_output=True)
    return d


BOARD = repo("board", "https://github.com/osnova-gmbh/board.git")
OTHER = repo("other", "git@github.com:osnova-gmbh/other.git")
COPY = repo("copy-of-board", "git@github.com:osnova-gmbh/board")       # a second clone, somewhere else
FORK = repo("fork", "https://github.com/someone/board.git")             # a fork that pulls from the rule's repository
subprocess.run(["git", "remote", "add", "upstream", "https://github.com/osnova-gmbh/board.git"], cwd=FORK, check=True,
               capture_output=True)
subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "x"], cwd=BOARD, check=True, capture_output=True,
               env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})
TWO = repo("two-remotes", "https://github.com/osnova-gmbh/board.git")       # a clone gh would not merge in by itself
subprocess.run(["git", "remote", "add", "upstream", "https://github.com/osnova-gmbh/other.git"], cwd=TWO, check=True,
               capture_output=True)
PINNED = repo("default-set", "https://github.com/osnova-gmbh/board.git")    # gh repo set-default named another one
subprocess.run(["git", "config", "remote.origin.gh-resolved", "osnova-gmbh/other"], cwd=PINNED, check=True,
               capture_output=True)
ELSEWHERE = repo("elsewhere", "https://git.example.invalid/osnova-gmbh/board.git")   # same name, not on github.com
WORKTREE = TMP / "wt"
subprocess.run(["git", "worktree", "add", "-q", str(WORKTREE)], cwd=BOARD, check=True, capture_output=True)
RULE = {"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "the user's call", "added_by": "the user",
        "added_at": "2026-12-11T10:00:00+0100"}
SHA = "0123456789abcdef0123456789abcdef01234567"
PIN = f"--match-head-commit {SHA}"
MERGE = f"gh pr merge 12 --admin --merge {PIN}"


class Base(unittest.TestCase):
    def setUp(self):
        self.green = True
        self.head = SHA                  # the pull request's head on GitHub
        self.asked = []
        old_forced, old_green = policy.FORCED, policy.PR_GREEN
        self.addCleanup(setattr, policy, "FORCED", old_forced)
        self.addCleanup(setattr, policy, "PR_GREEN", old_green)
        policy.FORCED = {"preset": "balanced", "repo_rules": [RULE]}

        def green(selector, rep, cwd, head):
            self.asked.append((selector, rep, cwd))
            return self.green and head == self.head
        policy.PR_GREEN = green


class CommandCheck(Base):
    def verdict(self, command, cwd=BOARD):
        return policy.command_verdict(command, str(cwd))

    def test_a_green_admin_merge_in_the_rules_repository_goes_through(self):
        for cmd in (MERGE, f"gh pr merge 12 --merge --admin --delete-branch {PIN}", f"gh pr merge --admin -m -d {PIN}",
                    f"gh pr merge feat/repo-rules --admin --merge --match-head-commit={SHA}",
                    f"gh pr merge https://github.com/osnova-gmbh/board/pull/12 --admin --merge {PIN}",
                    f"gh pr merge 12 --admin --merge -R osnova-gmbh/board {PIN}",
                    f"cd {BOARD.as_posix()} && {MERGE}"):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd, BOARD if not cmd.startswith("cd") else OTHER)
                self.assertEqual(v.action, "allow", v)
                self.assertIn("osnova-gmbh/board", v.why)

    def test_it_asks_github_about_the_right_pull_request(self):
        self.verdict(MERGE)
        self.assertEqual(self.asked[-1], ("12", "osnova-gmbh/board", str(BOARD)))   # always the rule's own repository
        self.verdict(f"cd {BOARD.as_posix()} && {MERGE}", OTHER)
        self.assertEqual(pathlib.Path(self.asked[-1][2]), BOARD)

    def test_other_repositories_are_untouched(self):
        for cmd, cwd in ((MERGE, OTHER), (f"{MERGE} -R osnova-gmbh/other", BOARD),
                         (f"gh pr merge https://github.com/osnova-gmbh/other/pull/3 --admin --merge {PIN}", BOARD),
                         (f"gh pr merge https://github.com/osnova-gmbh/other/pull/3 --admin --merge {PIN} -R osnova-gmbh/board", BOARD),
                         (MERGE, TMP), (f"{MERGE} -R osnova-gmbh/board", OTHER), (f"{MERGE} -R osnova-gmbh/board", TMP)):
            with self.subTest(cmd=cmd, cwd=cwd):
                v = self.verdict(cmd, cwd)
                self.assertEqual(v.action, "user", v)
                self.assertIn("skip-checks", v.need)

    def test_the_rule_follows_the_repository_not_the_folder(self):
        """Gap: a rule matched by any remote held in a fork whose upstream is the rule's repository. It holds where the
        folder is that repository (its origin remote), in every clone and worktree of it, and nowhere else."""
        for cwd in (BOARD, COPY, WORKTREE, WORKTREE / "sub"):
            with self.subTest(cwd=cwd):
                self.assertEqual(policy.repo_identity(str(cwd)), "osnova-gmbh/board")
                self.assertEqual(self.verdict(MERGE, cwd).action, "allow")
                self.assertIn("REPOSITORY RULES", policy.repo_rules_text(str(cwd)))
        self.assertEqual(policy.repo_identity(str(FORK)), "someone/board")
        for cmd in (MERGE, f"{MERGE} -R osnova-gmbh/board",
                    f"gh pr merge https://github.com/osnova-gmbh/board/pull/12 --admin --merge {PIN}"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.verdict(cmd, FORK).action, "user")
        self.assertEqual(policy.repo_rules_text(str(FORK)), "")

    def test_gh_merges_where_the_rule_holds_or_not_at_all(self):
        """Review: the folder's identity was origin, but gh, given no -R, prefers an upstream remote or a default set
        with gh repo set-default, so the merge could land in a repository without a rule. Without -R the folder may
        name no other repository; with -R it is that one; GitHub is always asked about the rule's own repository."""
        for cwd in (TWO, PINNED):
            with self.subTest(cwd=cwd):
                self.assertEqual(policy.repo_identity(str(cwd)), "osnova-gmbh/board")
                self.assertEqual(self.verdict(MERGE, cwd).action, "user")
                v = self.verdict(f"{MERGE} -R osnova-gmbh/board", cwd)
                self.assertEqual(v.action, "allow", v)
                self.assertEqual(self.asked[-1][1], "osnova-gmbh/board")
                self.assertEqual(self.verdict(f"{MERGE} -R osnova-gmbh/other", cwd).action, "user")
        self.assertEqual(policy.repo_identity(str(ELSEWHERE)), "")
        self.assertEqual(self.verdict(f"{MERGE} -R osnova-gmbh/board", ELSEWHERE).action, "user")
        self.assertEqual(policy.repo_rules_text(str(ELSEWHERE)), "")

    def test_nothing_in_front_of_gh_points_it_elsewhere(self):
        """Review: `GH_REPO=other gh pr merge ...` was let through, and gh merged in the other repository."""
        for cmd in (f"GH_REPO=osnova-gmbh/other {MERGE}", f"GH_HOST=example.invalid {MERGE}",
                    f"env GH_REPO=osnova-gmbh/other {MERGE}", f"$env:GH_REPO='osnova-gmbh/other'; {MERGE}",
                    f"export GH_REPO=osnova-gmbh/other && {MERGE}", f"sudo {MERGE}"):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.verdict(cmd).action, "allow")
        old = os.environ.get("GH_REPO")
        self.addCleanup(lambda: os.environ.pop("GH_REPO", None) if old is None else os.environ.update(GH_REPO=old))
        os.environ["GH_REPO"] = "osnova-gmbh/other"
        self.assertEqual(self.verdict(MERGE).action, "user")
        os.environ.pop("GH_REPO")
        self.assertEqual(self.verdict(f"/usr/bin/{MERGE}").action, "allow")

    def test_only_that_exact_step(self):
        for cmd in (f"gh pr merge 12 --admin --squash {PIN}", f"gh pr merge 12 --admin --rebase {PIN}",
                    f"gh pr merge 12 --admin {PIN}", f"{MERGE} --auto", f"{MERGE} && rm -rf build", f"{MERGE}; git push origin main",
                    f"gh pr merge 12 13 --admin --merge {PIN}", "gh api -X PUT repos/osnova-gmbh/board/pulls/12/merge",
                    "git push --no-verify origin feat/x"):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.verdict(cmd).action, "allow")

    def test_nothing_filled_in_at_run_time_and_no_file_read_in(self):
        """The rule lets one fixed command through: text the shell fills in (a command's output, a variable) or a file
        read into the merge's message is more than that step, and goes the normal way."""
        for cmd in (f'{MERGE} --body "$(echo hi)"', f'{MERGE} --body "$(cat ~/.ssh/id_rsa)"', f"{MERGE} -b `whoami`",
                    f'{MERGE} -b "$HOME"', f'{MERGE} -b "${{HOME}}"', f'{MERGE} -t "%USERNAME%"', f"{MERGE} -b <(cat x)",
                    f"{MERGE} --body-file notes.md", f"{MERGE} --body-file=notes.md", f"{MERGE} -F notes.md",
                    f"{MERGE} -F C:/Users/someone/.aws/credentials"):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.verdict(cmd).action, "allow")
        for cmd in (f'{MERGE} --body "plain text"', f'{MERGE} -t "Merge the rules" -b "no surprises"'):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.verdict(cmd).action, "allow")

    def test_a_merge_without_the_bypass_stays_as_the_policy_says(self):
        v = self.verdict(f"gh pr merge 12 --merge {PIN}")
        self.assertEqual((v.action, v.need), ("user", ("merge-pr",)))

    def test_the_merge_is_pinned_to_the_head_whose_checks_went_green(self):
        """Gap: checks green on one head, a new commit pushed, the merge would take the new one. The rule lets only a
        merge through that names the head commit with --match-head-commit, and only while that is still the head."""
        for cmd in ("gh pr merge 12 --admin --merge", f"gh pr merge 12 --admin --merge --match-head-commit {SHA[:12]}",
                    "gh pr merge 12 --admin --merge --match-head-commit", f"{MERGE} --match-head-commit {SHA}",
                    'gh pr merge 12 --admin --merge --match-head-commit "$(git rev-parse HEAD)"'):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.verdict(cmd).action, "allow")
        self.head = "f" * 40             # pushed to since: what went green is not what would merge
        self.assertEqual(self.verdict(MERGE).action, "user")
        self.head = SHA
        self.assertEqual(self.verdict(MERGE.replace(SHA, SHA.upper())).action, "allow")
        self.assertIn("--match-head-commit", policy.repo_rules_text(str(BOARD)))

    def test_red_or_pending_checks_stay_the_users(self):
        self.green = False
        self.assertEqual(self.verdict(MERGE).action, "user")

    def test_without_a_rule_nothing_changes(self):
        policy.FORCED = {"preset": "balanced"}
        self.assertEqual(self.verdict(MERGE).action, "user")
        self.assertEqual(self.asked, [])

    def test_the_hook_reads_it_the_same_way(self):
        """The command hook loads its own copy of the policy code, which reads the user's file."""
        f = TMP / "policy-hook.json"
        f.write_text(json.dumps(policy.FORCED), encoding="utf-8")
        old_env, load = os.environ.get("BOARD_POLICY"), policy_hook.load_policy
        self.addCleanup(lambda: os.environ.pop("BOARD_POLICY", None) if old_env is None
                        else os.environ.update(BOARD_POLICY=old_env))
        self.addCleanup(setattr, policy_hook, "load_policy", load)
        os.environ["BOARD_POLICY"] = str(f)

        def loaded(source=None):
            mod = load(source)
            mod.PR_GREEN = lambda *a: self.green and a[-1] == SHA
            return mod
        policy_hook.load_policy = loaded
        ask = lambda cwd: policy_hook.decide({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                              "tool_input": {"command": MERGE}, "cwd": str(cwd)})
        self.assertEqual(ask(BOARD)["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertEqual(ask(OTHER)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.green = False
        self.assertEqual(ask(BOARD)["hookSpecificOutput"]["permissionDecision"], "ask")


class Prompts(Base):
    def test_a_thread_in_the_repository_is_told(self):
        text = policy.repo_rules_text(str(BOARD))
        self.assertIn("In osnova-gmbh/board you may merge a pull request whose checks are all green with the admin "
                      "bypass", text)
        self.assertIn("gh pr merge <number> --admin --merge --match-head-commit <full head sha>", text)
        self.assertIn("(the user's call)", text)
        self.assertEqual(policy.repo_rules_text(str(OTHER)), "")
        self.assertEqual(policy.repo_rules_text(""), "")

    def test_the_threads_prompt_carries_it(self):
        mine = prompts.prompt_for("T5", {"cwd": str(BOARD), "prompt": "own words"})
        self.assertTrue(mine.startswith("own words\n\nREPOSITORY RULES"))
        other = prompts.prompt_for("T6", {"cwd": str(OTHER), "prompt": "own words"})
        self.assertTrue(other.startswith("own words"))
        self.assertNotIn("REPOSITORY RULES", other)
        self.assertIn("REPOSITORY RULES", prompts.prompt_for("T7", {"cwd": str(BOARD / "sub")}))

    def test_the_orchestrator_and_the_engine_see_every_rule(self):
        for text in (policy.orch_summary(), policy.engine_table()):
            self.assertIn("osnova-gmbh/board: merging a pull request whose checks are all green with the admin bypass",
                          text)
            self.assertIn("added by the user, 2026-12-11", text)
        self.assertIn("/api/policy/repo-rules", policy.orch_summary())
        policy.FORCED = {"preset": "balanced"}
        self.assertNotIn("REPOSITORY RULES", policy.engine_table())
        self.assertNotIn("Repository rules in force", policy.orch_summary())

    def test_claudes_own_safety_check_is_told_in_that_repository_only(self):
        self.assertTrue(any("osnova-gmbh/board" in x for x in policy.auto_mode_environment(str(BOARD))))
        self.assertFalse(any("osnova-gmbh/board" in x for x in policy.auto_mode_environment(str(OTHER))))

    def test_the_runs_settings_carry_it_for_that_repository_only(self):
        """What Claude's own safety check reads for a run (--settings, autoMode.environment)."""
        env = lambda cwd: json.loads(agents.claude_settings(cwd=str(cwd))).get("autoMode", {}).get("environment", [])
        self.assertTrue(any("osnova-gmbh/board" in x for x in env(BOARD)))
        self.assertFalse(any("osnova-gmbh/board" in x for x in env(OTHER)))
        self.assertFalse(any("osnova-gmbh/board" in x for x in env("")))

    def test_the_rules_change_the_signature(self):
        with_rule = policy.signature()
        policy.FORCED = {"preset": "balanced"}
        self.assertNotEqual(policy.signature(), with_rule)


class File(unittest.TestCase):
    def setUp(self):
        self.file = TMP / f"policy-{self._testMethodName}.json"
        self.file.unlink(missing_ok=True)       # the Api tests run the same tests again, on a fresh file
        old_forced, old_env = policy.FORCED, os.environ.get("BOARD_POLICY")
        self.addCleanup(setattr, policy, "FORCED", old_forced)
        self.addCleanup(lambda: os.environ.pop("BOARD_POLICY", None) if old_env is None
                        else os.environ.update(BOARD_POLICY=old_env))
        policy.FORCED = None
        os.environ["BOARD_POLICY"] = str(self.file)
        policy._cache.clear()

    def test_add_edit_remove(self):
        rule, why = policy.change_repo_rule({"action": "add", "repo": "https://github.com/osnova-gmbh/board.git",
                                             "note": " merge  green PRs ", "added_by": "the user, via the orchestrator"},
                                            "orchestrator")
        self.assertEqual(why, "")
        self.assertEqual((rule["repo"], rule["allow"], rule["note"], rule["added_by"]),
                         ("osnova-gmbh/board", ["admin-merge"], "merge green PRs", "the orchestrator"))
        self.assertEqual(rule["added_actor"], "orchestrator")
        self.assertTrue(rule["added_at"].startswith("20"))
        saved = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(saved["repo_rules"][0]["repo"], "osnova-gmbh/board")
        self.assertEqual(saved["preset"] if "preset" in saved else "balanced", "balanced")
        self.assertEqual(policy.load()["repo_rules"][0]["id"], rule["id"])
        self.assertEqual(policy.describe()["repo_rules"][0]["repo"], "osnova-gmbh/board")
        self.assertEqual([s["id"] for s in policy.describe()["repo_steps"]], ["admin-merge"])
        # the same repository twice: change the one there is
        self.assertIn("has a rule already", policy.change_repo_rule({"action": "add", "repo": "OSNOVA-GMBH/board"}, "user")[1])
        edited, why = policy.change_repo_rule({"action": "edit", "id": rule["id"], "note": "only merge commits"}, "user")
        self.assertEqual((why, edited["note"], edited["changed_by"], edited["added_by"]),
                         ("", "only merge commits", "the user", "the orchestrator"))
        self.assertEqual((edited["changed_actor"], edited["added_actor"]), ("user", "orchestrator"))
        self.assertEqual(policy.change_repo_rule({"action": "remove", "id": rule["id"]}, "user")[1], "")
        self.assertEqual(policy.load()["repo_rules"], [])

    def test_bad_changes_are_refused_and_nothing_is_written(self):
        for body in ({"action": "add", "repo": "board"}, {"action": "add", "repo": "a/b", "allow": ["push-default"]},
                     {"action": "add", "repo": "a/b", "allow": []}, {"action": "add", "repo": "a/b", "note": "x" * 301},
                     {"action": "edit", "id": "nope"}, {"action": "drop"}, "x"):
            with self.subTest(body=body):
                rule, why = policy.change_repo_rule(body, "user")
                self.assertIsNone(rule)
                self.assertTrue(why)
        self.assertFalse(self.file.exists())

    def test_any_rule_however_broken_never_stops_the_policy_loading(self):
        """Gap: a rule whose allow list held a list or an object crashed loading the policy (and with it the board)."""
        self.file.write_text(json.dumps({"preset": "balanced", "repo_rules": [
            {"repo": "a/b", "allow": [["admin-merge"]]}, {"repo": "c/d", "allow": [{"x": 1}, "admin-merge"]},
            {"repo": ["e/f"], "allow": ["admin-merge"]}, {"repo": "g/h", "allow": "admin-merge"}, None, 7, "x/y",
            {"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "id": {"x": 1}, "note": ["n"], "added_by": 5,
             "changed_by": {"who": 1}},
            {"repo": "OSNOVA-GMBH/board", "allow": ["admin-merge"]}]}), encoding="utf-8")
        pol = policy.load()
        self.assertEqual([r["repo"] for r in pol["repo_rules"]], ["c/d", "osnova-gmbh/board"])
        board = pol["repo_rules"][1]
        self.assertEqual((board["note"], board["added_by"], "changed_by" in board), ("", "", False))
        self.assertGreaterEqual(len([p for p in pol["problems"] if p.startswith("repo_rules")]), 7)
        self.assertEqual(policy.describe()["repo_rules"][1]["repo"], "osnova-gmbh/board")
        self.assertTrue(policy.signature())
        self.file.write_text(json.dumps({"preset": "balanced", "repo_rules": {"repo": "a/b"}}), encoding="utf-8")
        self.assertEqual(policy.load()["repo_rules"], [])
        for body in ({"action": "add", "repo": "a/b", "allow": [["admin-merge"]]},
                     {"action": "add", "repo": ["a/b"]}, {"action": "edit", "id": ["x"]}):
            with self.subTest(body=body):
                self.assertIsNone(policy.change_repo_rule(body, "user")[0])

    def test_a_hand_written_rule_can_be_changed_and_removed(self):
        """Gap: a rule written into the file without an id got one on the page that no change could find."""
        self.file.write_text(json.dumps({"preset": "balanced", "repo_rules": [
            {"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "by hand"},
            {"repo": "osnova-gmbh/other", "allow": ["admin-merge"]}]}), encoding="utf-8")
        shown = policy.describe()["repo_rules"]
        rid = shown[0]["id"]
        edited, why = policy.change_repo_rule({"action": "edit", "id": rid, "note": "changed on the page"}, "user")
        self.assertEqual((why, edited["note"], edited["changed_by"], edited["id"]), ("", "changed on the page", "the user", rid))
        self.assertEqual(policy.describe()["repo_rules"][0]["id"], rid)          # the page still knows it by that id
        self.assertEqual(policy.change_repo_rule({"action": "remove", "id": shown[1]["id"]}, "user")[1], "")
        self.assertEqual(policy.change_repo_rule({"action": "remove", "id": rid}, "user")[1], "")
        self.assertEqual(policy.load()["repo_rules"], [])

    def test_the_author_is_who_sent_it_never_what_the_request_says(self):
        """Gap: "added_by" came from the request body, so the orchestrator could record a rule as the user's own."""
        rule = policy.change_repo_rule({"action": "add", "repo": "osnova-gmbh/board", "added_by": "the user"},
                                       "orchestrator")[0]
        self.assertEqual(rule["added_by"], "the orchestrator")      # recorded as the orchestrator's, not the user's
        edited = policy.change_repo_rule({"action": "edit", "id": rule["id"], "note": "x", "added_by": "the user",
                                          "changed_by": "the user"}, "orchestrator")[0]
        self.assertEqual((edited["added_by"], edited["changed_by"]),
                         ("the orchestrator", "the orchestrator"))

    def test_a_change_hits_the_rule_the_page_shows(self):
        """Review: edit and remove looked through every entry, broken and left-out ones too, so "remove" could delete a
        broken entry and leave the rule in force, or let a hidden second rule for the repository take over."""
        self.file.write_text(json.dumps({"preset": "balanced", "repo_rules": [
            {"repo": "o/b", "allow": ["admin_merge"]},
            {"repo": "o/b", "allow": ["admin-merge"], "note": "good"},
            {"repo": "o/b", "allow": ["admin-merge"], "id": "x", "note": "hidden"}]}), encoding="utf-8")
        shown = policy.describe()["repo_rules"]
        self.assertEqual([r["note"] for r in shown], ["good"])
        edited = policy.change_repo_rule({"action": "edit", "id": shown[0]["id"], "note": "edited"}, "user")[0]
        self.assertEqual(edited["note"], "edited")
        self.assertEqual([r["note"] for r in policy.load()["repo_rules"]], ["edited"])
        self.assertEqual(policy.change_repo_rule({"action": "remove", "id": shown[0]["id"]}, "user")[1], "")
        self.assertEqual(policy.load()["repo_rules"], [])          # nothing hidden takes over

    def test_an_id_written_twice_names_one_rule_only(self):
        self.file.write_text(json.dumps({"preset": "balanced", "repo_rules": [
            {"id": "1", "repo": "o/a", "allow": ["admin-merge"]},
            {"id": "1", "repo": "o/b", "allow": ["admin-merge"]}]}), encoding="utf-8")
        pol = policy.load()
        ids = [r["id"] for r in pol["repo_rules"]]
        self.assertEqual(len(set(ids)), 2)
        self.assertTrue(any("used twice" in p for p in pol["problems"]))
        self.assertEqual(policy.change_repo_rule({"action": "remove", "id": ids[1]}, "user")[0]["repo"], "o/b")
        self.assertEqual([r["repo"] for r in policy.load()["repo_rules"]], ["o/a"])

    def test_a_broken_rule_does_not_block_adding_one_and_other_entries_stay(self):
        """Review: a broken entry for a repository blocked adding a rule for it ("has a rule already") with nothing
        on the page to change, and any save dropped entries that were not objects."""
        self.file.write_text(json.dumps({"preset": "balanced", "repo_rules": [
            "kept as written", {"repo": "o/b", "allow": ["admin_merge"]}]}), encoding="utf-8")
        rule, why = policy.change_repo_rule({"action": "add", "repo": "o/b"}, "user")
        self.assertEqual((why, rule["repo"]), ("", "o/b"))
        saved = json.loads(self.file.read_text(encoding="utf-8"))["repo_rules"]
        self.assertEqual(saved[0], "kept as written")
        self.assertEqual([r["allow"] for r in saved[1:]], [["admin-merge"]])
        self.assertEqual([r["repo"] for r in policy.load()["repo_rules"]], ["o/b"])

    def test_the_orchestrator_is_told_each_rules_id(self):
        """Review: the orchestrator was told to edit or remove a rule by its id, but never saw one."""
        self.file.write_text(json.dumps({"preset": "balanced", "repo_rules": [
            {"repo": "o/b", "allow": ["admin-merge"]}]}), encoding="utf-8")
        rid = policy.load()["repo_rules"][0]["id"]
        self.assertIn(f"id {rid}", policy.orch_summary())

    def test_a_broken_rule_in_the_file_is_left_out_and_named(self):
        self.file.write_text(json.dumps({"preset": "balanced", "repo_rules": [
            {"repo": "osnova-gmbh/board", "allow": ["admin-merge", "everything"]}, {"repo": "nope"},
            {"repo": "a/b", "allow": ["everything"]}]}), encoding="utf-8")
        pol = policy.load()
        self.assertEqual([(r["repo"], r["allow"]) for r in pol["repo_rules"]], [("osnova-gmbh/board", ["admin-merge"])])
        self.assertEqual(len([p for p in pol["problems"] if p.startswith("repo_rules")]), 3)


class FakeRequest(web.H):
    def __init__(self, body, agent="ORCH", cookie=False):
        raw = json.dumps(body).encode()
        self.path, self.rfile = "/api/policy/repo-rules", io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _json(self, code, obj):
        self.out = (code, obj)


def post(body, **kw):
    r = FakeRequest(body, **kw)
    r.do_POST()
    return r.out


class Api(File):
    def setUp(self):
        super().setUp()
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        config.DECISIONS.mkdir(parents=True, exist_ok=True)
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()

    def logged(self):
        return [json.loads(x) for x in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()] \
            if store.DECISIONS_LOG.exists() else []

    ASKED = "you may merge green pull requests in osnova-gmbh/board with the admin bypass"

    def user_says(self, text, **kw):
        store.state["messages"].append({"id": f"m{len(store.state['messages'])}", "thread": "ORCH", "text": text,
                                        "state": "sent", **kw})

    def own(self):
        self.file.write_text(json.dumps({"preset": "balanced", "own_orgs": ["osnova-gmbh"],
                                         "production_names": ["invoice processor"]}), encoding="utf-8")
        policy._cache.clear()

    def rules(self):
        return json.loads(self.file.read_text(encoding="utf-8")).get("repo_rules", []) if self.file.exists() else []

    def test_the_orchestrator_adds_one_for_the_user_and_it_is_logged(self):
        self.own()
        self.user_says("Yes: " + self.ASKED + ".")
        code, out = post({"action": "add", "repo": "osnova-gmbh/board", "note": "admin-bypass merges of green PRs",
                          "added_by": "the user, via the orchestrator", "words": self.ASKED})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["rule"]["added_by"], "the orchestrator")
        self.assertEqual(out["rule"]["added_actor"], "orchestrator")
        self.assertEqual(out["rule"]["words"], self.ASKED)
        self.assertEqual(out["policy"]["repo_rules"][0]["repo"], "osnova-gmbh/board")
        log = [x for x in self.logged() if x.get("decision") == "repo-rule"]
        self.assertEqual((log[-1]["source"], log[-1]["action"], log[-1]["repo"], log[-1]["by"], log[-1]["words"]),
                         ("orchestrator", "add", "osnova-gmbh/board", "the orchestrator", self.ASKED))
        self.assertEqual(self.rules()[0]["words"], self.ASKED)

    def test_a_rule_the_orchestrator_added_before_reads_as_the_orchestrators(self):
        old = {"id": "r1", "repo": "osnova-gmbh/board", "allow": ["admin-merge"], "added_by": "the user, via the orchestrator",
               "added_at": "2026-12-11T10:00:00+0100"}
        rule, _why = policy._repo_rule(old)
        self.assertEqual((rule["added_actor"], rule["added_by"]),
                         ("orchestrator", "the orchestrator (recorded as the user's before 13 Dec)"))
        mine = dict(old, added_by="the user", id="r2", repo="osnova-gmbh/other")
        self.assertEqual(policy._repo_rule(mine)[0]["added_actor"], "user")

    def test_without_the_users_words_the_orchestrator_adds_nothing(self):
        """P4: a request with no words, words nobody said, or words that are no yes became a rule 'by the user'."""
        self.own()
        body = {"action": "add", "repo": "osnova-gmbh/board"}
        self.assertEqual(post(body)[0], 403)                                       # no words at all
        self.assertEqual(post({**body, "words": self.ASKED})[0], 403)             # words no message of the user holds
        self.user_says("Can I let you merge green pull requests in osnova-gmbh/board with the admin bypass?")
        self.assertEqual(post({**body, "words": self.ASKED})[0], 403)             # a question is no yes
        for text in ("Don't " + self.ASKED, "Later, " + self.ASKED + ".", "No. " + self.ASKED,
                     self.ASKED.replace("osnova-gmbh/board", "the repo") + "."):
            with self.subTest(text=text):
                self.user_says(text)
                self.assertEqual(post({**body, "words": text})[0], 403)
        self.user_says("Yes, " + self.ASKED + ".", by_orch=True)                  # the orchestrator's own message
        self.assertEqual(post({**body, "words": self.ASKED})[0], 403)
        self.user_says("Yes, " + self.ASKED + ".", thread="T9")                   # said to another thread
        self.assertEqual(post({**body, "words": self.ASKED})[0], 403)
        self.assertEqual(self.rules(), [])
        self.assertEqual([x["decision"] for x in self.logged() if x["decision"].startswith("repo-rule")],
                         ["repo-rule-refused"] * 9)

    def test_not_for_production_and_not_for_other_peoples_repositories(self):
        self.own()
        for repo in ("osnova-gmbh/invoice-processor", "someone-else/board", "osnova-gmbh/production-board"):
            asked = f"you may merge green pull requests in {repo} with the admin bypass"
            self.user_says("Yes, " + asked + ".")
            with self.subTest(repo=repo):
                code, out = post({"action": "add", "repo": repo, "words": asked})
                self.assertEqual(code, 403, out)
        self.assertEqual(self.rules(), [])

    def test_the_orchestrator_may_remove_and_edit_the_note_without_words(self):
        self.own()
        rule = post({"action": "add", "repo": "osnova-gmbh/board"}, agent=None, cookie=True)[1]["rule"]
        self.assertEqual(post({"action": "edit", "id": rule["id"], "note": "only merge commits"})[0], 200)
        self.assertEqual(post({"action": "edit", "id": rule["id"], "allow": ["admin-merge"]})[0], 403)
        self.assertEqual(post({"action": "remove", "id": rule["id"]})[0], 200)
        self.assertEqual(self.rules(), [])

    def test_the_page_changes_them(self):
        rule = post({"action": "add", "repo": "osnova-gmbh/board"}, agent=None, cookie=True)[1]["rule"]
        self.assertEqual(rule["added_by"], "the user")
        self.assertEqual(post({"action": "remove", "id": rule["id"]}, agent=None, cookie=True)[0], 200)
        self.assertEqual(policy.load()["repo_rules"], [])

    def test_no_other_agent_may(self):
        for kw in ({"agent": "T94"}, {"agent": None}, {"agent": ""}, {"agent": "T94", "cookie": True}):
            with self.subTest(kw=kw):
                code, _out = post({"action": "add", "repo": "osnova-gmbh/board"}, **kw)
                self.assertEqual(code, 403)
        self.assertFalse(self.file.exists())

    def test_a_bad_rule_is_refused(self):
        self.assertEqual(post({"action": "add", "repo": "nope"}, agent=None, cookie=True)[0], 409)
        self.assertEqual(post({"action": "add", "repo": "nope"})[0], 403)

    def test_the_orchestrators_curl_is_not_stopped_by_the_hook(self):
        self.assertIn("/api/policy/repo-rules", web.AGENT_PATHS)
        old = os.environ.get("BOARD_PORT")
        self.addCleanup(lambda: os.environ.pop("BOARD_PORT") if old is None else os.environ.update(BOARD_PORT=old))
        os.environ["BOARD_PORT"] = str(config.PORT)
        cmd = (f'curl -s -X POST http://127.0.0.1:{config.PORT}/api/policy/repo-rules -H "Origin: http://127.0.0.1:'
               f'{config.PORT}" -H "Content-Type: application/json" --data-binary @rule.json')
        self.assertEqual(policy.board_own(cmd), [])
        self.assertIn("/api/policy/repo-rules", (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
