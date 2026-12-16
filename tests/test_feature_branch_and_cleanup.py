"""The user's standing rule (4 Dec): a thread pushes its own feature branch and opens or updates a PR without asking;
merge, pushes to main/master/staging/production, force-push, deploy and publishing stay the user's. Also the startup
clean-ups: a probe that became a work thread loses "probe: ", and a run-out snooze leaves no snoozeUntil behind.
Run:  python -I tests\\test_feature_branch_and_cleanup.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-feature-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import buttons, config, prompts, reviews, store, useronly
assert config.DATA == TMP, "tests must never touch the real data folder"

THREAD_MAY = [
    "Push the commits to the feature branch and open a PR into main.",
    "git push -u origin fix/parser-crash, then gh pr create --base main --fill.",
    "Push your own branch and update the PR.",
    "Push feat/main-menu to origin and open a pull request.",
    "gh pr create --fill",
    "Push to the feature branch fix/invoice-dates now; do it.",
    "git push origin feature/login-form",
    "Push the feature branch (branched off main) and open a PR against master.",
    "Push the commits to the feature branch, then open a pull request to staging.",
    "gh pr create --base production --fill; push to the feature branch feat/x.",
]
USER_ONLY = [
    "Push the branch.",                                   # which branch is unknown: still the user's
    "Push the fix.",
    "Push the fix to main.",
    "git push origin main",
    "git push origin HEAD",
    "Push to origin/main from the feature branch.",
    "Push the feature branch to staging.",
    "Push the release branch.",
    "Force-push the feature branch.",
    "git push --force origin feat/x",
    "git push --force-with-lease origin feat/x",
    "Push the feature branch and merge the PR.",
    "Merge PR #12.",
    "gh pr create --fill and gh pr merge --admin",
    "Push the feature branch, then deploy to production.",
    "Push the feature branch and publish the image.",
    # pushes beyond one branch
    "git push --all origin",
    "git push --tags origin feat/x",
    "git push --follow-tags origin feature/login-form",
    "git push --mirror origin",
    "git push origin --delete feat/old",
    "git push origin :feat/old",
    "Push all branches from the feature branch work.",
    "Push the tags for the feature branch.",
    # the target is a protected branch, though a feature branch is named
    "Push the feature branch into main.",
    "Push the commits from the feature branch onto master.",
    "Push feat/x into staging.",
    "Push the feature branch into production.",
    "Open a PR, then push the feature branch into main.",
    "Open a PR and push the feature branch into main.",
]


class FeatureBranchRule(unittest.TestCase):
    def test_feature_branch_push_and_pr_opening_are_the_threads_own(self):
        for text in THREAD_MAY:
            with self.subTest(text=text):
                self.assertFalse(useronly.affirms_user_only(text))

    def test_merge_protected_branches_force_deploy_publish_stay_the_users(self):
        for text in USER_ONLY:
            with self.subTest(text=text):
                self.assertTrue(useronly.affirms_user_only(text))

    def test_no_push_button_for_a_feature_branch_push(self):
        self.assertEqual(buttons.decision_actions("Your call: whether to push the feature branch feat/x now?"), [])
        self.assertEqual([a for a, _ in buttons.decision_actions("Your call: whether to push to main now?")], ["push"])
        self.assertEqual([a for a, _ in buttons.decision_actions("Your call: push the feature branch, or merge the PR?")],
                         ["merge"])

    def test_no_release_review_for_a_feature_branch_push(self):
        t = {}
        self.assertEqual(reviews.review_kinds("TX", t, {"needs": "push the feature branch and open a PR",
                                                  "checkpoint": "release"}), [])
        self.assertEqual(reviews.review_kinds("TX", t, {"needs": "merge the PR", "checkpoint": "release"}),
                         ["security", "quality"])
        self.assertEqual(reviews.review_kinds("TX", t, {"needs": "push to main", "checkpoint": "none"}),
                         ["security", "quality"])
        self.assertEqual(reviews.review_kinds("TX", t, {"needs": "nothing", "checkpoint": "release"}),
                         ["security", "quality"])

    def test_thread_rules_say_it(self):
        self.assertIn("push commits to your own feature branch and open or update a PR", prompts.RULES)
        self.assertIn("no merge of any PR", prompts.RULES)
        self.assertIn("no force-push", prompts.RULES)


class Cleanups(unittest.TestCase):
    def setUp(self):
        self.saved = (dict(store.state["threads"]), list(store.state["messages"]))

    def tearDown(self):
        store.state["threads"], store.state["messages"] = dict(self.saved[0]), list(self.saved[1])

    def msg(self, tid, **kw):
        store.state["messages"].append({"id": os.urandom(4).hex(), "thread": tid, "text": "x", "at": store.now(),
                                    "state": "answered", **kw})

    def test_probe_that_keeps_working_loses_its_prefix(self):
        store.state["threads"]["TP1"] = {"title": "probe: codex fallback", "kind": "probe", "probeDone": True}
        self.msg("TP1")
        self.assertFalse(store.drop_probe_prefix("TP1"))             # only its own question: still a probe
        self.msg("TP1", review="quality")
        self.assertFalse(store.drop_probe_prefix("TP1"))             # a review is not work for it
        self.msg("TP1")
        self.assertTrue(store.drop_probe_prefix("TP1"))
        self.assertEqual(store.state["threads"]["TP1"]["title"], "codex fallback")
        self.assertFalse(store.drop_probe_prefix("TP1"))             # once only

    def test_open_probe_keeps_its_prefix(self):
        store.state["threads"]["TP2"] = {"title": "probe: still looking", "kind": "probe"}
        self.msg("TP2"); self.msg("TP2")
        self.assertFalse(store.drop_probe_prefix("TP2"))
        self.assertEqual(store.state["threads"]["TP2"]["title"], "probe: still looking")

    def test_expired_snooze_is_cleared_live_one_kept(self):
        past = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
        future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        store.state["threads"]["TS1"] = {"title": "a", "status": "need", "snoozeUntil": past}
        store.state["threads"]["TS2"] = {"title": "b", "status": "need", "snoozeUntil": future}
        store.state["threads"]["TS3"] = {"title": "c", "status": "need", "snoozeUntil": None}
        self.assertTrue(store.clear_expired_snoozes())
        self.assertNotIn("snoozeUntil", store.state["threads"]["TS1"])
        self.assertNotIn("snoozeUntil", store.state["threads"]["TS3"])
        self.assertEqual(store.state["threads"]["TS2"]["snoozeUntil"], future)
        self.assertFalse(store.clear_expired_snoozes())

    def test_save_clears_expired_snoozes(self):
        past = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        store.state["threads"]["TS4"] = {"title": "d", "status": "need", "snoozeUntil": past}
        store.save_and_push()
        self.assertNotIn("snoozeUntil", store.state["threads"]["TS4"])
        self.assertNotIn("snoozeUntil", store.load()["threads"]["TS4"])
        self.assertFalse(config.STATE_FILE.exists())


if __name__ == "__main__":
    unittest.main()
