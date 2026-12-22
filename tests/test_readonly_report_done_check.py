"""Guarded auto-accept for read-only repository reports (no file changed) and for a code change that still needs proof."""
import importlib
import subprocess

from test_brakes_behavior import StateCase

TASK = ("board-1 test: read-only check of osnova-gmbh/{repo}. Give a short read-only report on the main/staging heads, "
        "top-level folders, test-file count and purpose.")
CLOSING = "\nDONE: read-only report\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
NOT_RUN = ("I did not run a test suite, server or browser: they do not apply to a read-only inventory with no edits.")


def report(repo, sha, staging, folders, tests, status_line="`git status --short | wc -l` -> 0", not_run=NOT_RUN):
    return (f"Read-only check of osnova-gmbh/{repo}; no file was edited.\n"
            f"- `gh api repos/osnova-gmbh/{repo}/branches/main --jq .commit.sha` -> {sha}\n"
            f"- `git ls-remote origin refs/heads/main refs/heads/staging` -> {sha} refs/heads/main, {staging} refs/heads/staging\n"
            f"- `git ls-tree --name-only HEAD` -> {folders}\n"
            f"- {status_line}\n"
            f"- `git ls-files 'tests/test_*.py' | wc -l` -> {tests}\n"
            f"Top-level folders: {folders}. {tests} test files; they cover the {repo} behavior.\n{not_run}" + CLOSING)


# one answer per thread, in the shape the four stuck threads gave (T21, T22, T23, T27)
ANSWERS = {
    "T21": report("cogit-runtime", "76366a36c0ffee1234567890abcdef1234567890", "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432",
                  ".github, docs, src, tests", 14),
    "T22": report("board", "718ef347f477b78a2aa02e2f950cb16fe2f47f5d", "0a1b2c3d4e5f60718293a4b5c6d7e8f901234567",
                  "board, static, prompts, tests, scripts", 212),
    "T23": report("cogit-web", "1111aaaa2222bbbb3333cccc4444dddd5555eeee", "6666ffff7777000088881111999922223333aaaa",
                  "app, public, tests", 31, not_run="I did not run tests, a server or a browser; none of that applies to a read-only task."),
    "T27": report("cogit-api", "abcdef0123456789abcdef0123456789abcdef01", "fedcba9876543210fedcba9876543210fedcba98",
                  "src, tests, migrations", 9, not_run="No test suite, server or browser was run - not applicable, nothing was edited."),
}
CODE_CHANGE = ("Changed board/decisions.py to accept the report.\n`git status --short | wc -l` -> 1\n"
               "I did not run the test suite, server or browser.\nDONE: edited the guard" + CLOSING)


class ReadOnlyReportDoneCheck(StateCase):
    def setUp(self):
        super().setUp()
        self.decisions_mod = importlib.import_module("board.decisions")
        self.start_server()

    def thread(self, answer, task=None):
        t = self.store.state["threads"]["T1"]
        t.update(status="need", run="idle", complete=True)
        self.answered(answer=answer, text=task or TASK.format(repo="x"), principal="user")
        return t

    def test_each_read_only_answer_has_read_proof_and_passes_the_guard(self):
        for tid, answer in ANSWERS.items():
            with self.subTest(thread=tid):
                self.assertTrue(self.decisions_mod.has_readonly_proof(answer))
                t = self.thread(answer)
                self.assertEqual(self.decisions_mod.auto_accept_guard_violation("T1", t, answer, check_pr=False), ("", ""))

    def test_a_read_only_answer_without_commands_is_still_refused_with_a_read_only_bounce(self):
        answer = "The main and staging heads match; there are 14 test files.\n" + NOT_RUN + CLOSING
        t = self.thread(answer)
        code, why = self.decisions_mod.auto_accept_guard_violation("T1", t, answer, check_pr=False)
        self.assertEqual(code, "unverified")
        self.assertEqual(why, self.decisions_mod.READONLY_UNPROVEN)
        bounce = self.decisions_mod.auto_accept_bounce_message(why)
        self.assertIn("changed no files", bounce)
        for demand in ("execute real live verification", "merged as required"):
            self.assertNotIn(demand, bounce)

    def test_the_bounce_for_other_refusals_is_unchanged(self):
        bounce = self.decisions_mod.auto_accept_bounce_message("report does not prove live execution or verification")
        self.assertIn("tests, server/browser checks", bounce)

    def test_a_failed_read_command_is_not_proof(self):
        answer = ANSWERS["T21"].replace("-> 14", "-> 14 (failed: exit 1)") + "\nThe gh api call failed with HTTP 404 Not Found."
        self.assertFalse(self.decisions_mod.has_readonly_proof(answer))

    def test_not_applicable_wording_alone_never_counts_as_proof(self):
        self.assertFalse(self.decisions_mod.has_readonly_proof(NOT_RUN + CLOSING))
        self.assertFalse(self.decisions_mod.has_live_verification_proof(ANSWERS["T21"]))  # the generic proof is unchanged

    def test_a_code_change_still_needs_real_test_and_run_proof(self):
        repo = self.tmp_repo()
        t = self.thread(CODE_CHANGE)
        t.update(cwd=repo, worktree=repo, branch="feature")
        self.assertFalse(self.decisions_mod.changed_no_files("T1", t))
        # even a read-only-looking answer with commands is refused when the thread changed code
        answer = ANSWERS["T21"]
        code, why = self.decisions_mod.auto_accept_guard_violation("T1", t, answer, check_pr=False)
        self.assertEqual((code, why), ("unverified", "report does not prove live execution or verification"))
        code, why = self.decisions_mod.auto_accept_guard_violation("T1", t, CODE_CHANGE, check_pr=False)
        self.assertEqual(code, "unverified")
        self.assertNotEqual(why, self.decisions_mod.READONLY_UNPROVEN)

    def tmp_repo(self):
        import tempfile
        d = tempfile.mkdtemp(prefix="ro-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", d]))
        def git(*a):
            subprocess.run(["git", "-c", "user.email=a@b.c", "-c", "user.name=t", *a], cwd=d, check=True, capture_output=True)
        git("init", "-q", "-b", "main")
        open(f"{d}/README.md", "w").write("hi\n")
        git("add", "."); git("commit", "-qm", "init")
        git("checkout", "-qb", "feature")
        import os
        os.makedirs(f"{d}/board")
        open(f"{d}/board/decisions.py", "w").write("x = 1\n")
        git("add", "."); git("commit", "-qm", "code")
        return d
