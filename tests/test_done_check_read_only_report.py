"""A read-only report thread passes the done check on its live read commands; a code change still needs test proof."""
import importlib
from unittest.mock import patch

from test_brakes_behavior import StateCase

CLOSING = "\nDONE: report written\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
READ_ONLY_ANSWERS = {
    "T21": ("Read-only check of osnova-gmbh/cogit-runtime. Live commands: `gh api repos/osnova-gmbh/cogit-runtime/branches/main "
            "--jq .commit.sha` -> 76366a36e1b0f5d5c0a1f1b0a5bd6c3f2b1a9e11; `git ls-remote origin refs/heads/main refs/heads/staging` "
            "-> 76366a36 refs/heads/main, 9f2c1d04 refs/heads/staging; `git status --short | wc -l` -> 0. "
            "I did not run a test suite, server or browser: this is a read-only task with no edits." + CLOSING),
    "T22": ("Heads of osnova-gmbh/board: `git ls-remote origin refs/heads/main refs/heads/staging` -> 718ef347 main, 07959d73 staging. "
            "Top-level folders via `git ls-tree --name-only HEAD` -> board, docs, scripts, static, tests. "
            "Test files: `git ls-tree -r --name-only HEAD tests | wc -l` -> 212. "
            "I did not run tests, a server or a browser; they do not apply to a read-only inventory." + CLOSING),
    "T23": ("`git rev-parse origin/main` -> 76366a36e1b0f5d5c0a1f1b0a5bd6c3f2b1a9e11 and `git rev-parse origin/staging` -> 9f2c1d04. "
            "`gh api repos/osnova-gmbh/x/contents --jq '.[].name'` returned src, tests, README.md. "
            "No test suite, server or browser was run since nothing was edited." + CLOSING),
    "T27": ("`curl -s https://api.github.com/repos/osnova-gmbh/y/branches/main` returned the sha 5d41402a; "
            "`git status --short | wc -l` -> 0. I did not run any tests, server or browser (read-only, no files changed)." + CLOSING),
}
CODE_CHANGE = ("Changed board/decisions.py so the handler returns HTTP 200. `git status --short` -> M board/decisions.py. "
               "I did not run a test suite, server or browser." + CLOSING)
THREAD = {"id": "T1", "title": "board-1 test: read-only check", "goal": "short read-only report", "cwd": "", "status": "need"}


class ReadOnlyReport(StateCase):
    def setUp(self):
        super().setUp()
        self.reviewgate = importlib.import_module("board.reviewgate")

    def guard(self, answer, work):
        self.store.state["threads"]["T1"].update(THREAD)
        with patch.object(self.reviewgate, "work_of", return_value=work):
            return self.engine_decisions.auto_accept_guard_violation("T1", self.store.state["threads"]["T1"], answer, check_pr=False)

    def test_each_read_only_answer_passes_with_no_files_changed(self):
        for tid, answer in READ_ONLY_ANSWERS.items():
            with self.subTest(thread=tid):
                self.assertTrue(self.engine_decisions.has_live_verification_proof(answer, read_only=True))
                self.assertEqual(self.guard(answer, {}), ("", ""))
                self.assertEqual(self.guard(answer, {"files": 0, "paths": []}), ("", ""))

    def test_the_same_answers_are_not_proof_without_the_read_only_measure(self):
        for answer in READ_ONLY_ANSWERS.values():
            self.assertFalse(self.engine_decisions.has_live_verification_proof(answer))

    def test_a_code_change_answer_is_still_refused(self):
        for work in ({"files": 1, "paths": ["board/decisions.py"]}, {"files": 2, "paths": []}, {"ci": "red"}):
            with self.subTest(work=work):
                self.assertEqual(self.guard(CODE_CHANGE, work)[0], "unverified")
                self.assertEqual(self.guard(READ_ONLY_ANSWERS["T21"], work)[0], "unverified")

    def test_a_claim_of_edits_with_a_read_command_is_not_read_only_proof(self):
        self.assertFalse(self.engine_decisions.has_live_verification_proof(CODE_CHANGE, read_only=True))

    def test_a_real_failure_stays_a_failure_for_a_read_only_thread(self):
        failed = "`gh api repos/o/r/branches/main` -> HTTP 403, access denied. I could not run a server." + CLOSING
        self.assertFalse(self.engine_decisions.has_live_verification_proof(failed, read_only=True))

    def test_a_read_only_report_without_commands_is_still_refused(self):
        bare = "The heads match and the folders look right. I did not run a test suite." + CLOSING
        self.assertEqual(self.guard(bare, {})[0], "unverified")

    def test_the_bounce_for_a_read_only_thread_asks_for_no_tests_or_merges(self):
        text = self.engine_decisions.auto_accept_bounce_message("report does not prove live execution", read_only=True)
        self.assertIn("no tests", text)
        self.assertNotIn("green and merged", text)
        self.assertIn("green and merged", self.engine_decisions.auto_accept_bounce_message("x"))
