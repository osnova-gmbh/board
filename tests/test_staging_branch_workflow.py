"""Behavioral tests for dedicated staging branch workflow: merge queue, cloudmerge, pr_sweep,
watchdog, prompts, selfupdate (staging vs main), HTTP health/update, and checks.yml triggers.
"""
import importlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

import yaml

from clean_pr_github import pr_text_answer

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BOARD_REPO = "osnova-gmbh/board"
POLICY_SRC = (ROOT / "board" / "policy.py").read_text(encoding="utf-8")


def _detach_board() -> dict[str, object]:
    return {k: sys.modules.pop(k) for k in list(sys.modules) if k == "board" or k.startswith("board.")}


def _git(repo: pathlib.Path, *args: str) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    r = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "core.autocrlf=false", *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert r.returncode == 0, f"git {' '.join(args)} failed: {r.stderr or r.stdout}"
    return r.stdout.strip()


@unittest.skipUnless(shutil.which("git"), "needs git")
class SelfUpdateBranchTrackingTests(unittest.TestCase):
    """Real git origin with staging + main, real Board HTTP server, isolated BOARD_DATA."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-staging-su-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.settings_path = self.tmp / "board-settings.json"
        self.settings_path.write_text("{}", encoding="utf-8")
        self.enterContext(patch.dict(
            os.environ,
            BOARD_DATA=str(self.data),
            BOARD_POLICY="strict",
            BOARD_SELF_UPDATE="0",
            BOARD_SELF_UPDATE_BRANCH="",
            BOARD_SESSION="",
            BOARD_PORT="0",
            BOARD_SETTINGS=str(self.settings_path),
            BOARD_AUTHORITY=str(self.tmp / "authority.md"),
        ))
        saved = _detach_board()
        self.addCleanup(lambda: (_detach_board(), sys.modules.update(saved)))
        self.config = importlib.import_module("board.config")
        self.ghcalls = importlib.import_module("board.ghcalls")
        self.runs = importlib.import_module("board.runs")
        self.selfupdate = importlib.import_module("board.selfupdate")
        self.store = importlib.import_module("board.store")
        self.web = importlib.import_module("board.web")
        self.store.state = {"threads": {"T1": {"run": "idle"}}, "messages": [], "permissions": []}

        # Real bare origin with diverging main and staging branches.
        self.origin = self.tmp / "origin.git"
        self.work = self.tmp / "work"
        self.staging_live = self.tmp / "board-staging"
        self.main_live = self.tmp / "board-main"
        _git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        _git(self.tmp, "clone", "-q", str(self.origin), str(self.work))
        _git(self.work, "checkout", "-q", "-b", "main")
        (self.work / "board").mkdir(parents=True, exist_ok=True)
        (self.work / "static").mkdir(parents=True, exist_ok=True)
        (self.work / "board" / "policy.py").write_text(POLICY_SRC, encoding="utf-8")
        (self.work / "board" / "app.py").write_text("v = 1\n", encoding="utf-8")
        (self.work / "static" / "board.js").write_text("console.log(1)\n", encoding="utf-8")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "initial")
        _git(self.work, "push", "-q", "origin", "main")
        _git(self.work, "checkout", "-q", "-b", "staging")
        _git(self.work, "push", "-q", "origin", "staging")
        self.base_sha = _git(self.work, "rev-parse", "HEAD")

        _git(self.tmp, "clone", "-q", "-b", "staging", str(self.origin), str(self.staging_live))
        _git(self.tmp, "clone", "-q", "-b", "main", str(self.origin), str(self.main_live))

        self.restarts: list[int] = []
        self.enterContext(patch.object(self.runs, "restart_board", lambda: self.restarts.append(1)))
        self.enterContext(patch.object(self.selfupdate, "canary_check", return_value=(True, "")))
        self.enterContext(patch.object(self.selfupdate, "main_checks", lambda _c: ""))
        self.enterContext(patch.object(self.selfupdate, "SETTLE", 60.0))
        self.enterContext(patch.object(self.selfupdate, "MIN_GAP", 600.0))
        self.enterContext(patch.object(self.selfupdate, "QUIET", 60.0))
        self.selfupdate._s.update(checked=0.0, target="", seenAt=0.0, state="current", why="", logged="", restartDue="")
        self.selfupdate._sigs.clear()
        self.selfupdate.seen(0)

    def _commit_on(self, branch: str, rel: str, content: str, msg: str) -> str:
        _git(self.work, "checkout", "-q", branch)
        target = self.work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", msg)
        _git(self.work, "push", "-q", "origin", branch)
        return _git(self.work, "rev-parse", "HEAD")

    def test_staging_checkout_tracks_origin_staging_and_ignores_main(self) -> None:
        staging_sha = self._commit_on("staging", "static/board.js", "console.log('staging-2')\n", "staging page update")
        main_sha = self._commit_on("main", "static/board.js", "console.log('main-2')\n", "main page update")
        self.assertNotEqual(staging_sha, main_sha)

        # Auto mode with NO explicit self_update.branch: detects checkout upstream origin/staging.
        self.settings_path.write_text(json.dumps({"self_update": {"mode": "auto"}}), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, BOARD_SELF_UPDATE="1"))
        self.enterContext(patch.object(self.selfupdate, "REPO", self.staging_live))
        self.enterContext(patch.object(self.selfupdate, "LOG", self.data / "updates-staging.jsonl"))
        self.selfupdate.mark_start()

        self.assertEqual(self.selfupdate.target_branch(), "staging")
        self.assertEqual(self.selfupdate.tick(now=10_000.0), "ready")
        self.assertEqual(self.selfupdate.tick(now=10_120.0), "current")
        self.assertEqual(_git(self.staging_live, "rev-parse", "HEAD"), staging_sha)
        self.assertEqual(_git(self.main_live, "rev-parse", "HEAD"), self.base_sha)

        # main_runs queries GitHub Actions push runs for --branch staging (never hardcoded main).
        seen_args: list[list[str]] = []
        with patch.object(shutil, "which", return_value="gh"), patch.object(
            self.ghcalls,
            "json_call",
            side_effect=lambda _cat, args, **_kw: (seen_args.append(args), [{"headSha": staging_sha, "status": "completed", "conclusion": "success"}])[1],
        ):
            runs_map = self.selfupdate.main_runs()
        self.assertIsNotNone(runs_map)
        self.assertIn(staging_sha, runs_map or {})
        self.assertEqual(seen_args[0][seen_args[0].index("--branch") + 1], "staging")

    def test_explicit_self_update_branch_pins_staging_and_main_stays_manual_on_main(self) -> None:
        staging_sha = self._commit_on("staging", "static/board.js", "console.log('staging-pinned')\n", "staging pinned")
        main_sha = self._commit_on("main", "static/board.js", "console.log('main-only')\n", "main only")

        # Explicit self_update.branch="staging" blocks updates when checked out on a different branch.
        self.settings_path.write_text(json.dumps({"self_update": {"mode": "auto", "branch": "staging"}}), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, BOARD_SELF_UPDATE="1"))
        self.enterContext(patch.object(self.selfupdate, "REPO", self.staging_live))
        self.enterContext(patch.object(self.selfupdate, "LOG", self.data / "updates-pin.jsonl"))
        self.selfupdate.mark_start()
        _git(self.staging_live, "checkout", "-q", "-b", "feat/local-test")
        self.assertEqual(self.selfupdate.tick(now=20_000.0), "off")
        self.assertIn("not staging", self.selfupdate.view()["why"])
        _git(self.staging_live, "checkout", "-q", "staging")
        self.selfupdate._s.update(checked=0.0, target="", seenAt=0.0, state="current", why="", logged="")
        self.assertEqual(self.selfupdate.tick(now=20_000.0), "ready")
        self.assertEqual(self.selfupdate.tick(now=20_120.0), "current")
        self.assertEqual(_git(self.staging_live, "rev-parse", "HEAD"), staging_sha)

        # Main checkout (mode: manual, on main) does not auto-update, and forced update pulls only origin/main.
        self.settings_path.write_text(json.dumps({"self_update": {"mode": "manual"}}), encoding="utf-8")
        self.enterContext(patch.object(self.selfupdate, "REPO", self.main_live))
        self.enterContext(patch.object(self.selfupdate, "LOG", self.data / "updates-main.jsonl"))
        self.selfupdate._s.update(checked=0.0, target="", seenAt=0.0, state="current", why="", logged="")
        self.selfupdate.mark_start()

        self.assertEqual(self.selfupdate.target_branch(), "main")
        self.assertEqual(self.selfupdate.run_once(force=False), "off")
        self.assertEqual(_git(self.main_live, "rev-parse", "HEAD"), self.base_sha)
        self.assertEqual(self.selfupdate.run_once(force=True), "current")
        self.assertEqual(_git(self.main_live, "rev-parse", "HEAD"), main_sha)

    def test_health_endpoint_reports_tracked_staging_and_main_branches_over_http(self) -> None:
        self.settings_path.write_text(json.dumps({"self_update": {"mode": "auto", "branch": "staging"}}), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, BOARD_SELF_UPDATE="1"))
        self.enterContext(patch.object(self.selfupdate, "REPO", self.staging_live))
        self.selfupdate.mark_start()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), self.web.H)
        port = int(srv.server_address[1])
        self.web.HOSTS = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.web.ORIGINS = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))

        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            payload = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()
        self.assertEqual(payload["branch"], "staging")
        self.assertEqual(payload["selfUpdateMode"], "auto")
        self.assertEqual(payload["selfUpdateBranch"], "staging")


@unittest.skipUnless(shutil.which("git"), "needs git")
class StagingMergeQueueAndCloudMergeTests(unittest.TestCase):
    """Real git repo with origin/staging, real ownbranches/policy/store, doubled GitHub API boundary."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-staging-mq-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.settings_path = self.tmp / "board-settings.json"
        self.settings_path.write_text(
            json.dumps({"merge_queue": {"default": "direct", "repos": {BOARD_REPO: "trunk-direct"}}}),
            encoding="utf-8",
        )
        self.policy_path = self.tmp / "policy.json"
        self.policy_path.write_text(
            json.dumps({
                "preset": "strict",
                "own_orgs": ["osnova-gmbh"],
                "repo_rules": [{"repo": BOARD_REPO, "allow": ["admin-merge"], "note": "test", "added_by": "user"}],
            }),
            encoding="utf-8",
        )
        self.enterContext(patch.dict(
            os.environ,
            BOARD_DATA=str(self.data),
            BOARD_POLICY=str(self.policy_path),
            BOARD_SETTINGS=str(self.settings_path),
            BOARD_TARGET_BRANCH="",
            BOARD_MERGE_QUEUE="",
            BOARD_TRUNK_DIRECT="",
        ))
        saved = _detach_board()
        self.addCleanup(lambda: (_detach_board(), sys.modules.update(saved)))
        self.cloud = importlib.import_module("board.cloud")
        self.cloudmerge = importlib.import_module("board.cloudmerge")
        self.config = importlib.import_module("board.config")
        self.ghcalls = importlib.import_module("board.ghcalls")
        self.mergequeue = importlib.import_module("board.mergequeue")
        self.ownbranches = importlib.import_module("board.ownbranches")
        self.pr_sweep = importlib.import_module("board.pr_sweep")
        self.prompts = importlib.import_module("board.prompts")
        self.store = importlib.import_module("board.store")
        self.watchdog = importlib.import_module("board.watchdog")

        # Real git repo with both origin/main and origin/staging plus a feature branch.
        self.remote = self.tmp / "origin.git"
        self.repo = self.tmp / "board-repo"
        _git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.remote))
        _git(self.tmp, "clone", "-q", str(self.remote), str(self.repo))
        _git(self.repo, "checkout", "-q", "-b", "main")
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.repo, "add", "app.py")
        _git(self.repo, "commit", "-q", "-m", "initial")
        _git(self.repo, "push", "-q", "-u", "origin", "main")
        _git(self.repo, "checkout", "-q", "-b", "staging")
        _git(self.repo, "push", "-q", "-u", "origin", "staging")
        _git(self.repo, "checkout", "-q", "-b", "feat/staging-change")
        (self.repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(self.repo, "commit", "-q", "-am", "feature change")
        self.feat_sha = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "-q", "-u", "origin", "feat/staging-change")
        _git(self.repo, "remote", "set-url", "origin", f"https://github.com/{BOARD_REPO}.git")

        self.store.state = {
            "threads": {
                "ORCH": {"id": "ORCH", "run": "idle"},
                "T1": {
                    "id": "T1",
                    "title": "staging feature",
                    "engine": "claude",
                    "cloud": True,
                    "cwd": str(self.repo),
                    "run": "idle",
                    "status": "working",
                    "waitingProbe": "holder",
                },
            },
            "messages": [],
            "permissions": [],
        }
        self.store.flush()
        self.ownbranches.record("T1", "git switch -c feat/staging-change")
        self.ownbranches.record_pushed("T1", "git push -u origin feat/staging-change")

    def test_target_branch_and_mode_resolution(self) -> None:
        # Auto-targets staging for osnova-gmbh/board when origin/staging exists.
        self.assertEqual(
            self.mergequeue.target_branch_for(BOARD_REPO, default_branch="main", cwd=str(self.repo)),
            "staging",
        )
        # Other repos without explicit override stay on default_branch.
        self.assertEqual(
            self.mergequeue.target_branch_for("osnova-gmbh/other", default_branch="main", cwd=str(self.repo)),
            "main",
        )
        # Explicit settings override works per repo and globally.
        self.assertEqual(
            self.mergequeue.target_branch_for(
                BOARD_REPO,
                {"merge_queue": {"target_branches": {BOARD_REPO: "main"}}},
                default_branch="main",
                cwd=str(self.repo),
            ),
            "main",
        )
        self.assertEqual(
            self.mergequeue.target_branch_for(
                "osnova-gmbh/other",
                {"merge_queue": {"target_branch": {"repos": {"osnova-gmbh/other": "develop"}}}},
                default_branch="main",
            ),
            "develop",
        )
        # Non-default integration branch (staging) uses direct landing; main keeps trunk-direct.
        self.assertEqual(
            self.mergequeue.mode_for(BOARD_REPO, base_branch="staging", default_branch="main"),
            "direct",
        )
        self.assertEqual(
            self.mergequeue.mode_for(BOARD_REPO, base_branch="main", default_branch="main"),
            "trunk-direct",
        )

    def test_cloudmerge_merges_green_staging_pr_directly_and_blocks_main_and_promotion(self) -> None:
        pr_state: dict[str, Any] = {
            "state": "OPEN",
            "headRefName": "feat/staging-change",
            "headRefOid": self.feat_sha,
            "isCrossRepository": False,
            "baseRefName": "staging",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}],
            "mergeCommit": {"oid": self.feat_sha},
        }
        mutations: list[list[str]] = []

        def fake_github(args: list[str], _cwd: str, _timeout: float) -> tuple[int, str, str]:
            if args[:2] == ["pr", "view"]:
                return 0, json.dumps(pr_state), ""
            if args[:2] == ["api", f"repos/{BOARD_REPO}"]:
                return 0, json.dumps({"default_branch": "main", "visibility": "public"}), ""
            if pr_text_answer(args) is not None:
                return 0, json.dumps(pr_text_answer(args)), ""
            if args[0] == "api" and args[1].startswith(f"repos/{BOARD_REPO}/pulls/") and "/commits?" in args[1]:
                return 0, json.dumps([{"sha": pr_state["headRefOid"], "author": {"login": "owner"}, "commit": {"message": "staging change"}}]), ""
            if args[:2] == ["api", f"repos/{BOARD_REPO}/branches/staging"]:
                return 0, json.dumps({"name": "staging", "protected": False}), ""
            if args[:2] == ["api", f"repos/{BOARD_REPO}/branches/main"]:
                return 0, json.dumps({"name": "main", "protected": True}), ""
            if args[0] == "api" and "/compare/" in args[1]:
                return 0, json.dumps({"behind_by": 0}), ""
            raise AssertionError(f"unexpected gh call: {args}")

        def fake_mutation(args: list[str], _cwd: str) -> tuple[int, str]:
            mutations.append(args)
            return 0, "merged"

        with patch.object(self.ghcalls, "RUNNER", fake_github), patch.object(self.cloudmerge, "RUN", fake_mutation):
            # 1. Green owned feature PR targeting staging lands directly without --admin or Trunk.
            self.store.state["threads"]["T1"]["reviewOk"] = {"quality": {"verdict": "approve",
                "src": [{"kind": "pr", "repo": BOARD_REPO, "pr": 42, "head": self.feat_sha}]}}
            res = self.cloudmerge.request("T1", BOARD_REPO, 42, self.feat_sha)
            self.assertEqual(res, {"ok": True, "reason": "", "commit": self.feat_sha})
            self.assertEqual(
                mutations,
                [["pr", "merge", "42", "-R", BOARD_REPO, "--merge", "--match-head-commit", self.feat_sha]],
            )

            # 2. Worker reply points the cloud thread at staging's push workflow run (not main).
            msg = {
                "id": "m1",
                "thread": "T1",
                "state": "answered",
                "text": "work",
                "at": self.store.now(),
                "answer": f"DONE: ok\nMERGE REQUEST: {BOARD_REPO}#42 {self.feat_sha}",
            }
            self.store.state["messages"].append(msg)
            self.assertTrue(self.cloudmerge.handle("T1", msg))
            deadline = time.monotonic() + 5.0
            outcomes: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                outcomes = [m for m in self.store.load()["messages"] if m["id"] != "m1"]
                if outcomes:
                    break
                time.sleep(0.02)
            self.assertEqual(len(outcomes), 1)
            self.assertIn("actions/runs?branch=staging&event=push", outcomes[0]["text"])

            # 3. Feature PR targeting main is refused while staging is the repo's integration target.
            mutations.clear()
            pr_state["baseRefName"] = "main"
            refused_main = self.cloudmerge.request("T1", BOARD_REPO, 42, self.feat_sha)
            self.assertFalse(refused_main["ok"])
            self.assertIn("staging", refused_main["reason"])
            self.assertEqual(mutations, [])

            # 4. Explicit staging -> main promotion PR is also refused for cloud auto-merge.
            pr_state["headRefName"] = "staging"
            refused_promo = self.cloudmerge.request("T1", BOARD_REPO, 42, self.feat_sha)
            self.assertFalse(refused_promo["ok"])
            self.assertEqual(mutations, [])

    def test_pr_sweep_watchdog_prompts_and_cloud_target_staging(self) -> None:
        # Watchdog resolves staging as the base branch when origin/staging exists.
        self.assertEqual(self.watchdog._target_base(BOARD_REPO, str(self.repo)), "staging")

        # Prompts and cloud instructions explicitly direct agents to open PRs against staging.
        prompt_text = self.prompts.prompt_for("T1", {"cwd": str(self.repo), "prompt": "Fix bug"})
        self.assertIn("gh pr create --base staging", prompt_text)
        self.assertIn("promotion pull requests through Trunk", prompt_text)
        native_payload = self.cloud.native_text("T1", self.store.state["threads"]["T1"], "Continue", "sid-1", False)
        self.assertIn("gh pr create --base staging", native_payload)

        # pr_sweep merges green feature PRs into staging directly and skips main promotion PRs.
        staging_pr = {
            "number": 50,
            "state": "OPEN",
            "headRefName": "feat/staging-change",
            "headRefOid": self.feat_sha,
            "baseRefName": "staging",
            "isDraft": False,
            "isCrossRepository": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "updatedAt": "2025-01-01T00:00:00Z",
            "comments": [],
            "files": [{"path": "README.md", "additions": 1, "deletions": 0}],
            "additions": 1,
            "deletions": 0,
            "mergeCommit": {"oid": self.feat_sha},
            "statusCheckRollup": [{"__typename": "CheckRun", "name": "lint", "conclusion": "SUCCESS"}],
        }
        promo_pr = {
            **staging_pr,
            "number": 51,
            "headRefName": "staging",
            "baseRefName": "main",
        }
        mutations: list[list[str]] = []

        def fake_github(args: list[str], _cwd: str, _timeout: float) -> tuple[int, str, str]:
            if args == ["api", "rate_limit"]:
                return 0, json.dumps({"resources": {"core": {"remaining": 5000, "limit": 5000}, "graphql": {"remaining": 5000, "limit": 5000}}}), ""
            if args[:2] == ["pr", "view"]:
                return 0, json.dumps(staging_pr if args[2] == "50" else promo_pr), ""
            if args[:2] == ["pr", "diff"]:
                return 0, "diff --git a/README.md b/README.md\n+++ b/README.md\n@@ -1 +1 @@\n+docs\n", ""
            if args[:2] == ["api", "-i"] and args[-1] == f"repos/{BOARD_REPO}":
                return 0, "HTTP/2.0 200 OK\n\n" + json.dumps({"default_branch": "main"}), ""
            if args[:2] == ["api", f"repos/{BOARD_REPO}"]:
                return 0, json.dumps({"default_branch": "main", "visibility": "public"}), ""
            if pr_text_answer(args) is not None:
                return 0, json.dumps(pr_text_answer(args)), ""
            if args[0] == "api" and args[1].startswith(f"repos/{BOARD_REPO}/pulls/") and "/commits?" in args[1]:
                listed = staging_pr if "/pulls/50/" in args[1] else promo_pr
                return 0, json.dumps([{"sha": listed["headRefOid"], "author": {"login": "owner"}, "commit": {"message": "staging change"}}]), ""
            if args[:2] == ["api", f"repos/{BOARD_REPO}/branches/staging"]:
                return 0, json.dumps({"name": "staging", "protected": False}), ""
            if args[0] == "api" and "/compare/" in args[1]:
                return 0, json.dumps({"behind_by": 0}), ""
            raise AssertionError(f"unexpected gh call: {args}")

        prs = [
            {"number": 50, "branch": "feat/staging-change", "head": self.feat_sha, "fork": False, "draft": False, "raw": staging_pr},
            {"number": 51, "branch": "staging", "head": self.feat_sha, "fork": False, "draft": False, "raw": promo_pr},
        ]
        w = {"cwd": str(self.repo), "branches": {"feat/staging-change": "T1"}, "prs": {}, "sweep": True}
        self.store.state["threads"]["T1"]["status"] = "need"
        self.store.state["threads"]["T1"].pop("waitingProbe", None)
        self.store.state["messages"].append({
            "id": "m_done",
            "thread": "T1",
            "state": "answered",
            "answeredAt": self.store.now(),
            "answer": "Implemented change and ran pytest: 5 passed in 0.2s.",
        })
        with patch.object(self.ghcalls, "RUNNER", fake_github), patch.object(
            self.cloudmerge, "RUN", side_effect=lambda a, _c: (mutations.append(a), (0, "merged"))[1]
        ):
            self.pr_sweep.sweep(BOARD_REPO, w, prs, self.store.ts("2025-01-02T00:00:00Z"))

        self.assertEqual(
            mutations,
            [["pr", "merge", "50", "-R", BOARD_REPO, "--merge", "--match-head-commit", self.feat_sha]],
        )
        self.assertEqual(self.store.state["ciWatch"]["landed"].get(f"{BOARD_REPO}#50"), self.feat_sha)
        self.assertNotIn(f"{BOARD_REPO}#51", self.store.state["ciWatch"]["landed"])


class ChecksWorkflowStagingTriggerTests(unittest.TestCase):
    def test_checks_yml_triggers_pull_request_and_push_for_staging_and_main(self) -> None:
        doc = yaml.safe_load((ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8"))
        triggers = doc.get("on") if "on" in doc else doc[True]
        self.assertEqual(set(triggers["pull_request"]["branches"]), {"main", "staging"})
        self.assertEqual(set(triggers["push"]["branches"]), {"main", "staging"})
        self.assertIn("merge_group", triggers)
        self.assertIn("workflow_dispatch", triggers)
        self.assertNotIn("trunk-merge/**", triggers["push"]["branches"])


if __name__ == "__main__":
    unittest.main()
