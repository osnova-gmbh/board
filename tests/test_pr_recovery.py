"""Disk-backed reconciliation with real Board admission, a real Git repository and a real gh process; only the paid
provider launch (runs.start_run) is captured."""
import hashlib
import hmac
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TEMP = tempfile.TemporaryDirectory()
os.environ["BOARD_DATA"] = TEMP.name
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, events, ownbranches, pr_recovery as recovery, runs, store

FAKE_GH = pathlib.Path(__file__).resolve().parent / "fixtures" / "fake_gh.py"
REPO = "org/project"
HEAD = "a" * 40


class Recovery(unittest.TestCase):
    def setUp(self):
        with recovery.SqliteBoardStore.recovery_database(config.DATA) as db:
            db.execute("DELETE FROM prs")
        from tests.claim_github import install
        install()
        self.repo = pathlib.Path(TEMP.name) / "repo"
        if not self.repo.exists():
            self.repo.mkdir()
            git = ["git", *config.GIT_SAFE, "-C", str(self.repo)]
            subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
            subprocess.run([*git, "remote", "add", "origin", f"https://github.com/{REPO}.git"], check=True, capture_output=True)
        self.thread = {"id": "T1", "cwd": str(self.repo), "cloud": True, "run": "idle", "status": "working"}
        store.state.update(threads={"T1": self.thread}, messages=[])
        self.pr = {"headRefOid": HEAD, "headRefName": "feat/t1", "baseRefName": "main", "isCrossRepository": False,
                   "state": "OPEN", "mergeable": "CONFLICTING", "statusCheckRollup": [{"name": "tests", "conclusion": "SUCCESS"}]}
        self.listing = None
        ownbranches.record("T1", "git switch -c feat/t1")
        recovery.track(REPO, 1, "T1", "feat/t1", "main")
        self.install_gh()
        self.launch = self.enterContext(patch.object(runs, "start_run"))

    def install_gh(self):
        """A real gh executable first on PATH serves the pull request (self.pr) and the open-PR listing."""
        bin_dir = pathlib.Path(TEMP.name) / "bin"
        bin_dir.mkdir(exist_ok=True)
        self.state_file, self.log_file = pathlib.Path(TEMP.name) / "gh-state.json", pathlib.Path(TEMP.name) / "gh-calls.jsonl"
        if os.name == "nt":
            (bin_dir / "gh.cmd").write_text(f'@"{sys.executable}" "{FAKE_GH}" %*\r\n', encoding="utf-8")
        else:
            launcher = bin_dir / "gh"
            launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_GH}" "$@"\n', encoding="utf-8")
            launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
        self.enterContext(patch.dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                                     FAKE_GH_STATE=str(self.state_file), FAKE_GH_LOG=str(self.log_file)))
        self.publish()

    def publish(self):
        responses = [{"match": "pulls?", "data": self.listing}] if self.listing is not None else []
        responses.append({"match": "pr view", "data": self.pr})
        self.state_file.write_text(json.dumps({"responses": responses, "default": "main"}), encoding="utf-8")

    def step(self, now):
        self.publish()
        for row in recovery.due(now):
            recovery.reconcile(row, now)

    def test_conflict_retry_budget_survives_new_heads_and_escalates_once(self):
        self.thread["hold"] = {"by": "user"}
        self.step(1)
        self.launch.assert_not_called()
        self.thread.pop("hold")
        for i in range(3):
            self.pr["headRefOid"] = str(i) * 40
            self.step(5000 * (i+1))
            self.assertEqual(self.launch.call_count, i+1)
            self.assertEqual(self.thread["retry"]["attempts"], i+1)
            self.assertEqual(self.thread["retry"]["lastFailure"], "merge-repair")
            self.assertGreater(store.ts(self.thread["retry"]["nextTry"]), 5000 * (i+1))
            msg = store.state["messages"][-1]
            self.assertIn(self.pr["headRefOid"], msg["text"])
            msg["state"] = "answered"
        self.step(20000)
        self.step(25000)
        self.assertEqual(self.launch.call_count, 3)
        self.assertTrue(any(e["decision"] == "pr-recovery" for e in events.events_box()["pending"]))

    def test_ci_failure_then_green_dispatches_head_bound_review(self):
        self.pr.update(mergeable="MERGEABLE", statusCheckRollup=[{"name": "tests", "conclusion": "FAILURE"}])
        self.step(1)
        msg = store.state["messages"][-1]
        self.assertIn("failed CI", msg["text"])
        msg["state"] = "answered"
        self.pr.update(headRefOid="b"*40, statusCheckRollup=[{"name": "tests", "conclusion": "SUCCESS"}])
        self.step(1000)
        review = store.state["messages"][-1]
        self.assertEqual(review["review"], "quality")
        self.assertEqual(review["recoveryHead"], "b"*40)
        self.thread["reviewOk"] = {"quality": {"src": [{"kind": "pr", "pr": "1", "repo": REPO, "head": HEAD}]}}
        self.assertFalse(recovery.review_required(REPO, 1, "T1", HEAD))
        self.assertTrue(recovery.review_required(REPO, 1, "T1", "b"*40))

    def test_hook_only_accelerates_owned_pr_and_ejection_checks_live_head(self):
        self.pr["mergeable"] = "MERGEABLE"
        self.step(1)
        raw = json.dumps({"repository": {"full_name": REPO}, "pull_request": {"number": 1}}).encode()
        with patch.object(config, "setting", return_value="secret"):
            self.assertEqual(recovery.webhook(raw, {})[0], 403)
            self.assertFalse(recovery.due(2))
            sig = hmac.new(b"secret", raw, hashlib.sha256).hexdigest()
            self.assertEqual(recovery.webhook(raw, {"X-Hub-Signature-256": "sha256="+sig})[0], 202)
            self.assertEqual(len(recovery.due(2)), 1)
        self.assertTrue(recovery.ejection(REPO, 1, "T1", "c"*40))
        self.step(3)
        self.launch.assert_not_called()
        self.assertTrue(recovery.ejection(REPO, 1, "T1", HEAD))
        self.step(4)
        self.launch.assert_called_once()

    def test_backfill_only_matching_open_same_repo_claims_and_semantic_stop(self):
        item = {"number": 7, "head": {"repo": {"full_name": REPO}, "ref": "feat/t1"},
                "base": {"ref": "main", "repo": {"default_branch": "main"}}}
        fork = {**item, "number": 9, "head": {"repo": {"full_name": "someone/fork"}, "ref": "feat/t1"}}
        self.listing = [item, fork]
        self.publish()
        next(recovery.discover())
        self.listing = None
        self.publish()
        rows = recovery.due(1)
        self.assertEqual({r["pr"] for r in rows}, {1, 7})
        recovery.reconcile(rows[0], 1)
        msg = store.state["messages"][-1]
        msg.update(state="answered", answer="PR RECOVERY: judgement")
        recovery.judgement("T1", msg)
        recovery.reconcile(recovery.due(2000)[0], 2000)
        self.launch.assert_called_once()

    def test_ten_thousand_rows_are_claimed_in_disjoint_bounded_batches(self):
        with recovery.SqliteBoardStore.recovery_database(config.DATA) as db:
            db.executemany("INSERT INTO prs(repo,pr,tid,branch,base,due) VALUES(?,?,?,?,?,0)",
                           ((REPO, n, f"T{n}", f"feat/t{n}", "main") for n in range(2, 10001)))
        first, second = ({row["pr"] for row in recovery.due(10)} for _ in range(2))
        self.assertEqual(len(first), recovery.BATCH)
        self.assertEqual(len(second), recovery.BATCH)
        self.assertTrue(first.isdisjoint(second))
