"""Steps the board used to hold for the user by mistake now classify as what they are, while the real production,
main-branch and credentials steps next to them still classify as before. Each case is a string the classifier reads
(board/policy.py command_verdict, board/useronly.py go_ahead_classes, board/buttons.py vet): nothing runs.
Run:  python -I tests\\test_narrowed_classes.py
"""
import atexit
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-narrowed-classes-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import buttons, config, grants, policy, store, useronly

assert config.DATA == TMP, "tests must never touch the real data folder"

# 19 Dec, T587: a copy of the Board untarred into %TEMP%, then a check that no .env came with it
UNTAR_CHECK = ('cd "$(cygpath -m "$TEMP")/t587-live" && tar -xf board.tar -C board && git -C board rev-parse origin/main '
               '> out/board-revision.txt; cat out/board-revision.txt; ls board | head -20; '
               'ls -a board | grep -E "^\\.env$|board-settings" || echo "no env/settings"')


class Base(unittest.TestCase):
    def setUp(self) -> None:
        policy.FORCED = {"preset": "balanced"}
        self.addCleanup(setattr, policy, "FORCED", None)

    def verdict(self, command: str) -> tuple[str, list[str]]:
        v = policy.command_verdict(command, str(TMP), {}, set())
        return v.action, list(v.classes)


class FeatureBranchNamedRelease(Base):
    def test_a_release_topic_branch_push_is_the_threads_own(self) -> None:
        self.assertEqual(self.verdict("git push -u origin release-prov-task2"), ("pass", ["push-feature"]))
        self.assertEqual(useronly.go_ahead_classes("Run git push -u origin release-prov-task2 and open the PR."),
                         ["push-feature"])

    def test_the_release_branch_itself_still_needs_the_user(self) -> None:
        for command in ("git push origin release", "git push origin release/1.2", "git push origin release-1.2",
                        "git push origin releases-v3", "git push origin main"):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), ("user", ["push-default"]))


class KeyFileNamedOnlyAsAPattern(Base):
    def test_checking_a_copy_has_no_env_file_is_no_credentials_step(self) -> None:
        action, classes = self.verdict(UNTAR_CHECK)
        self.assertNotEqual(action, "user")
        self.assertNotIn("change-credentials", classes)
        self.assertEqual(policy.credential_kinds('ls -a board | grep -E "^\\.env$"'),
                         [("use-credentials", 'grep -E "^\\.env$"')])

    def test_reading_or_writing_the_key_file_still_is(self) -> None:
        for command in ("grep KEY .env", "grep --color KEY .env", "grep -e TOKEN board/.env", "cat board/.env", "grep -r KEY .env",
                        "grep -rn TOKEN config/.env", "rg TOKEN .env", "rg -g '*.env' TOKEN",
                        'cat board/.env | grep -E "^\\.env$"', "echo x > .env", "grep -f .env notes.txt"):
            with self.subTest(command=command):
                action, classes = self.verdict(command)
                self.assertEqual(action, "user")
                self.assertIn("change-credentials", classes)

    def test_a_recursive_search_whose_pattern_names_a_key_file_reads_no_key(self) -> None:
        # it reads the same files as any other recursive search of the folder: the pattern only names .env
        for command in ('grep -r "\\.env" .', 'grep -rn "process\\.env" src', 'rg -n "\\.env" src',
                        "git ls-files '*credentials.json'", "find . -name .env"):
            with self.subTest(command=command):
                action, classes = self.verdict(command)
                self.assertNotEqual(action, "user")
                self.assertNotIn("change-credentials", classes)


class LiveCheckOfALocalServer(Base):
    LOCAL = ("Run the attachments live test against a local live server.",
             "Run the live end-to-end verification against the live server on localhost.",
             "Start a local live server and run the end-to-end verification against it.",
             "Run the live SQLite/HTTP trial against a local server with live data in a temp folder.")
    PRODUCTION = ("Restart the live server on localhost.", "Run the live test against the production server.",
                  "Run the live test against the live server.", "Deploy to production now.")

    def test_a_live_verification_against_a_local_server_is_no_production_step(self) -> None:
        for text in self.LOCAL:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), [])
                self.assertEqual(useronly.user_classes(text), {})

    def test_production_and_live_systems_still_are(self) -> None:
        for text in self.PRODUCTION:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), ["production"])

    def test_its_button_is_kept_and_a_production_button_still_dropped(self) -> None:
        store.state.setdefault("threads", {})
        kept = buttons.vet("T1", [{"label": "Run live e2e check", "text": self.LOCAL[1]}])
        self.assertEqual([o["label"] for o in kept], ["Run live e2e check"])
        dropped = buttons.vet("T1", [{"label": "Run the check", "text": "Restart the live server on localhost."}])
        self.assertEqual(dropped, [])


class WhatStaysTheUsersAlone(Base):
    def test_production_main_credentials_and_money_are_never_an_approvers(self) -> None:
        for c in ("production", "push-default", "merge-pr", "use-credentials", "create-credentials",
                  "change-credentials", "spend-small", "spend-big", "delete-data"):
            with self.subTest(cls=c):
                self.assertIn(c, grants.USER_ALONE)
                t = {"askedClasses": [c], "needs": "a step"}
                self.assertEqual(grants.approve_held(t, "Yes, go ahead.", "ORCH"), ([], [c]))
                self.assertNotIn("goAheads", t)

    def test_only_the_orchestrator_or_a_named_supervisor_approve(self) -> None:
        for by in ("user", "orchestrator", "T6", "supervisor:", "supervisor:Bad Name"):
            with self.subTest(by=by):
                t = {"askedClasses": ["provision"], "needs": "a step"}
                self.assertEqual(grants.approve_held(t, "Yes, go ahead.", by), ([], []))
                self.assertNotIn("goAheads", t)
        t = {"askedClasses": ["provision"], "needs": "a test VPS"}
        self.assertEqual(grants.approve_held(t, "Yes, go ahead.", "supervisor:remote-agent"), (["provision"], []))
        self.assertEqual(grants.approved_by(t, "provision"), "supervisor:remote-agent")
        self.assertEqual(grants.current(t).get("provision"), "user")
        self.assertEqual([g["by"] for g in grants.describe(t)], ["supervisor:remote-agent"])


if __name__ == "__main__":
    unittest.main()
