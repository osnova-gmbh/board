"""Wave 6B queue configuration, GitHub interactions and policy."""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = pathlib.Path(tempfile.mkdtemp(prefix="board-wave6b-")).resolve()
os.environ["BOARD_DATA"] = str(DATA)
unittest.addModuleCleanup(shutil.rmtree, DATA, ignore_errors=True)
sys.path.insert(0, str(ROOT))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import cloudmerge, config, mergequeue, ownbranches, policy, store

REPO = "osnova-gmbh/board"
HEAD = "a" * 40


class Queue(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, BOARD_MERGE_QUEUE="", GH_REPO="", GH_HOST=""))
        self.settings = DATA / "settings.json"
        self.settings.write_text("{}", encoding="utf-8")
        self.enterContext(patch.object(config, "SETTINGS_FILE", self.settings))
        self.info = {"state": "OPEN", "headRefName": "feat/mine", "headRefOid": HEAD, "baseRefName": "main",
                     "isCrossRepository": False, "mergeCommit": {"oid": "b" * 40}, "comments": [],
                     "commits": [{"oid": HEAD, "committedDate": "2026-01-02T00:00:00Z"}],
                     "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}]}
        self.calls = []

    def view(self, args, cwd):
        if args[0] == "pr":
            return self.info
        if "/compare/" in args[1]:
            return {"behind_by": 0}
        return {"default_branch": "main"}

    def gh_run(self, args, cwd):
        self.calls.append(args)
        if args[1] == "comment":
            self.info["comments"].append({"body": args[-1], "createdAt": "2026-01-03T00:00:00Z"})
        return 0, ""

    def land(self, mode=None):
        return mergequeue.land(REPO, 12, HEAD, str(DATA), run=self.gh_run, view=self.view, mode=mode)

    def test_workflow(self):
        workflow = (ROOT / ".github/workflows/checks.yml").read_text(encoding="utf-8")
        self.assertFalse((ROOT / "scripts" / "check_merge_losses.py").exists())
        self.assertNotIn("  merge-losses:", workflow)
        self.assertIn("branches: [main, 'trunk-merge/**']", workflow)
        self.assertIn("\n  merge_group:\n", workflow)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", workflow)

    def test_configuration(self):
        self.assertEqual(mergequeue.mode_for(REPO), "direct")
        self.settings.write_text(json.dumps({"merge_queue": {"default": "github", "repos": {REPO: "trunk"}}}), encoding="utf-8")
        self.assertEqual(mergequeue.mode_for(REPO.upper()), "trunk")
        self.assertEqual(mergequeue.mode_for("other/project"), "github")
        os.environ["BOARD_MERGE_QUEUE"] = "auto"
        self.assertEqual(mergequeue.mode_for(REPO), "direct")
        self.assertEqual(mergequeue.mode_for(REPO, {"trunk": True}), "trunk")
        self.info["statusCheckRollup"].append({"context": "trunk-merge", "state": "PENDING"})
        self.assertTrue(self.land()["already"])
        self.assertEqual(self.calls, [])

    def test_trunk_once_per_head(self):
        self.info["comments"].append({"body": "/trunk merge", "createdAt": "2026-01-01T00:00:00Z"})
        self.assertEqual(self.land("trunk"), dict(ok=True, queued=True, queue="trunk", commit="", reason=""))
        self.assertTrue(self.land("trunk")["already"])
        self.assertEqual(self.calls, [["pr", "comment", "12", "-R", REPO, "--body", "/trunk merge"]])
        self.info["headRefOid"] = "c" * 40
        self.assertFalse(self.land("trunk")["ok"])
        self.assertEqual(len(self.calls), 1)

    def test_running_trunk_and_github(self):
        self.info["statusCheckRollup"].append({"name": "trunk-merge", "status": "IN_PROGRESS"})
        self.assertTrue(self.land("auto")["already"])
        self.assertEqual(self.land("github"), dict(ok=True, queued=True, queue="github", commit="", reason=""))
        self.assertEqual(self.calls, [["pr", "merge", "12", "-R", REPO, "--auto", "--squash", "--match-head-commit", HEAD]])

    def test_failed_queue_does_not_admin_merge(self):
        def fail(args, cwd):
            self.calls.append(args)
            return 1, "queue unavailable"
        res = mergequeue.land(REPO, 12, HEAD, "", run=fail, view=self.view, mode="trunk")
        self.assertFalse(res["ok"] or res["queued"])
        self.assertIn("queue unavailable", res["reason"])
        self.assertEqual(len(self.calls), 1)

    def test_local_comment(self):
        self.enterContext(patch.object(policy, "repo_identity", return_value=REPO))
        self.enterContext(patch.object(policy, "gh_target_is_identity", return_value=True))
        self.enterContext(patch.object(policy, "_gh_json", self.view))
        self.enterContext(patch.object(policy, "_merge_main_ci", return_value={"state": "green"}))
        def verdict(body):
            return policy.command_verdict(f'gh pr comment 12 --body "{body}"', str(DATA), own_branches=["feat/mine"]).action
        self.assertIn(verdict("/trunk merge"), ("none", "allow"))
        self.info["statusCheckRollup"][0]["conclusion"] = "FAILURE"
        self.assertEqual(verdict("/trunk merge"), "refuse")
        self.assertIn(verdict("ordinary comment"), ("none", "allow"))

    def test_cloud_outcomes(self):
        self.enterContext(patch.dict(store.state["threads"], T1={"cloud": True, "cwd": str(DATA)}))
        self.enterContext(patch.object(policy, "repo_identity", return_value=REPO))
        self.enterContext(patch.object(policy, "load", return_value={"repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}))
        self.enterContext(patch.object(ownbranches, "of", return_value={"feat/mine"}))
        self.enterContext(patch.object(policy, "_gh_json", self.view))
        self.enterContext(patch.object(policy, "_merge_main_ci", return_value={"state": "green"}))
        self.enterContext(patch.object(cloudmerge, "RUN", self.gh_run))
        self.enterContext(patch.object(cloudmerge, "VIEW", self.view))
        log = self.enterContext(patch.object(store, "log_decision"))
        for mode, label in (("direct", "merge commit"), ("trunk", "Trunk Merge Queue"), ("github", "GitHub Merge Queue")):
            os.environ["BOARD_MERGE_QUEUE"] = mode
            res = cloudmerge.request("T1", REPO, 12, HEAD)
            reply = cloudmerge.reply_text(REPO, 12, HEAD, res)
            self.assertIn(label, reply)
            self.assertIn("#12", reply)
            self.assertIn("main's run", reply)
            entry = log.call_args.args[0]
            self.assertEqual(entry["decision"], "cloud-merge" if mode == "direct" else "cloud-merge-queued")
            self.assertEqual(entry["queue"], mode)
        os.environ["BOARD_MERGE_QUEUE"] = "auto"
        self.info["statusCheckRollup"].append({"context": "trunk-merge", "state": "PENDING"})
        self.assertTrue(cloudmerge.request("T1", REPO, 12, HEAD)["already"])
        self.info["statusCheckRollup"][0]["conclusion"] = "FAILURE"
        self.assertFalse(cloudmerge.request("T1", REPO, 12, HEAD)["ok"])
        self.assertEqual(len(self.calls), 3)
