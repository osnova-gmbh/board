"""Real-behavior tests for the local Windows staging verification helper.

Exercises real bare origin, Main checkout, isolated Staging checkout, detached git worktrees,
real pytest subprocess execution, HTTP API endpoints, cloudmerge gating, and ORCH review rounds.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_real_http_lifecycle import BoardCase


def _git(cwd: pathlib.Path, *args: str, env: dict[str, str] | None = None) -> str:
    run_env = dict(os.environ if env is None else env)
    run_env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    r = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=Board Test", "-c", "user.email=test@example.invalid",
         "-c", "core.autocrlf=false", *args],
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {cwd}: {r.stderr or r.stdout}")
    return r.stdout.strip()


def _wait_for(predicate, timeout_s: float = 30.0, step_s: float = 0.05) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(step_s)
    raise AssertionError(f"condition did not become true within {timeout_s}s")


class WindowsStagingVerifyBehaviorTests(BoardCase):
    def setUp(self) -> None:
        super().setUp()
        from board import app, cloud, cloudmerge, config, ghcalls, ownbranches, rounds, runs, status, stops, winverify
        self.app = app
        self.cloud = cloud
        self.cm = cloudmerge
        self.config = config
        self.ghcalls = ghcalls
        self.own = ownbranches
        self.rounds = rounds
        self.runs = runs
        self.status = status
        self.stops = stops
        self.wv = winverify

        # Real git topology: bare origin, running Main checkout, isolated Staging checkout, and Cloud clone.
        self.origin_repo = self.data / "origin.git"
        self.main_repo = self.data / "main-checkout"
        self.staging_repo = self.data / "staging-checkout"
        self.cloud_repo = self.data / "cloud-clone"
        self.git_config = self.data / "gitconfig"
        self.git_config.write_text(
            f'[url "{self.origin_repo.as_posix()}"]\n\tinsteadOf = https://github.com/osnova-gmbh/board.git\n',
            encoding="utf-8",
        )
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": str(self.git_config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "BOARD_STAGING_DIR": str(self.staging_repo),
            "BOARD_WIN_VERIFY_ENABLED": "1",
            "BOARD_WIN_VERIFY_ALLOW_NON_WINDOWS": "1",
            "BOARD_WIN_VERIFY_AUTO": "1",
            "BOARD_WIN_VERIFY_MERGE_GATE": "1",
        }))

        self.origin_repo.mkdir()
        _git(self.origin_repo, "init", "--bare", "-b", "main")

        # Seed origin/main via a temporary clone.
        seed = self.data / "seed"
        _git(self.data, "clone", "https://github.com/osnova-gmbh/board.git", str(seed))
        _git(seed, "checkout", "-b", "main")
        (seed / "README.md").write_text("# board\n", encoding="utf-8")
        (seed / "scripts").mkdir()
        (seed / "scripts" / "board_env.py").write_text("PORT = 7821\n", encoding="utf-8")
        (seed / "board").mkdir()
        (seed / "board" / "__init__.py").write_text("", encoding="utf-8")
        (seed / "board" / "helper.py").write_text("def mode() -> str:\n    return 'posix'\n", encoding="utf-8")
        (seed / "tests").mkdir()
        (seed / "tests" / "test_dual_environment_workflow.py").write_text(
            "import os\n"
            "from scripts import board_env\n\n"
            "def test_staging_port_and_isolated_data():\n"
            "    assert board_env.PORT == 7821\n"
            "    assert os.environ.get('BOARD_DATA', '') != ''\n",
            encoding="utf-8",
        )
        _git(seed, "add", ".")
        _git(seed, "commit", "-m", "initial")
        _git(seed, "push", "-u", "origin", "main")
        self.base_sha = _git(seed, "rev-parse", "HEAD")

        _git(self.data, "clone", "--branch", "main", "https://github.com/osnova-gmbh/board.git", str(self.main_repo))
        _git(self.data, "clone", "--branch", "main", "https://github.com/osnova-gmbh/board.git", str(self.staging_repo))
        _git(self.data, "clone", "--branch", "main", "https://github.com/osnova-gmbh/board.git", str(self.cloud_repo))

        # Staging .env explicitly uses port 7821 (isolated from Main port 7820).
        (self.staging_repo / ".env").write_text("BOARD_PORT=7821\n", encoding="utf-8")
        # Main checkout has an uncommitted marker file to prove it is never touched or reset.
        (self.main_repo / "main-untracked.txt").write_text("keep-main-untouched\n", encoding="utf-8")
        (self.staging_repo / "staging-untracked.txt").write_text("keep-staging-untouched\n", encoding="utf-8")

        # Point config.HERE at our simulated Main checkout so Main-guard checks exercise the real guard.
        self.enterContext(patch.object(self.config, "HERE", self.main_repo))

        # Prevent threads.enqueue from trying to launch external Claude/Codex CLIs while still recording real messages.
        self.started_runs: list[tuple[str, dict]] = []
        self.enterContext(patch.object(self.runs, "start_run", side_effect=lambda tid, msg: self.started_runs.append((tid, dict(msg)))))

        self.store.state.update(
            threads={
                "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "run": "idle", "cwd": str(self.main_repo), "driver": "board"},
                "T9": {
                    "id": "T9",
                    "title": "Windows fix cloud thread",
                    "engine": "claude",
                    "cloud": True,
                    "cwd": str(self.main_repo),
                    "run": "idle",
                    "status": "need",
                    "driver": "board",
                    "needs": "",
                    "options": [],
                },
            },
            messages=[],
            permissions=[],
        )
        self.store.flush()

    def _push_cloud_branch(self, branch: str, files: dict[str, str], msg: str = "cloud change") -> str:
        existing = _git(self.cloud_repo, "branch", "--list", branch)
        if existing:
            _git(self.cloud_repo, "checkout", branch)
        else:
            _git(self.cloud_repo, "checkout", "main")
            _git(self.cloud_repo, "checkout", "-b", branch, "main")
        for rel, content in files.items():
            path = self.cloud_repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        _git(self.cloud_repo, "add", ".")
        _git(self.cloud_repo, "commit", "-m", msg)
        sha = _git(self.cloud_repo, "rev-parse", "HEAD")
        _git(self.cloud_repo, "push", "-u", "origin", branch)
        return sha

    def _assert_checkouts_unmutated(self) -> None:
        self.assertEqual(_git(self.main_repo, "rev-parse", "HEAD"), self.base_sha)
        self.assertEqual(_git(self.main_repo, "branch", "--show-current"), "main")
        self.assertEqual((self.main_repo / "main-untracked.txt").read_text(encoding="utf-8"), "keep-main-untouched\n")
        self.assertEqual(_git(self.staging_repo, "rev-parse", "HEAD"), self.base_sha)
        self.assertEqual(_git(self.staging_repo, "branch", "--show-current"), "main")
        self.assertEqual((self.staging_repo / "staging-untracked.txt").read_text(encoding="utf-8"), "keep-staging-untouched\n")
        wt_lines = _git(self.staging_repo, "worktree", "list", "--porcelain").splitlines()
        worktrees = [ln for ln in wt_lines if ln.startswith("worktree ")]
        self.assertEqual(len(worktrees), 1, f"leaked detached worktree: {worktrees}")

    def test_detects_windows_paths_diff_markers_signal_parsing_and_cloud_rules(self) -> None:
        det_paths = self.wv.needs_windows_verification(
            ["scripts/board_env.py", "scripts/restart-when-idle.ps1", "board/local_worktree.py", "README.md"]
        )
        self.assertTrue(det_paths["required"])
        self.assertIn("scripts/board_env.py", det_paths["paths"])
        self.assertIn("scripts/restart-when-idle.ps1", det_paths["paths"])
        self.assertIn("board/local_worktree.py", det_paths["paths"])

        diff_win = (
            "diff --git a/board/acl.py b/board/acl.py\n"
            "+++ b/board/acl.py\n"
            "@@ -1,2 +1,5 @@\n"
            "+if sys.platform == 'win32':\n"
            "+    flags = subprocess.CREATE_NO_WINDOW\n"
            "+    subprocess.run(['icacls', path])\n"
        )
        det_diff = self.wv.needs_windows_verification(["board/acl.py"], diff_win)
        self.assertTrue(det_diff["required"])
        self.assertIn("win32-platform", det_diff["markers"])
        self.assertIn("windows-process-flags", det_diff["markers"])
        self.assertIn("windows-acl", det_diff["markers"])

        det_plain = self.wv.needs_windows_verification(["docs/notes.md"], "+just documentation\n")
        self.assertFalse(det_plain["required"])

        sha = "a" * 40
        parsed = self.wv.parse(
            f"> **WINDOWS VERIFY REQUEST**: `osnova-gmbh/board@feat/win-fix` `{sha}` "
            "tests=tests/test_dual_environment_workflow.py,tests/test_windows_codex_restart.py\n"
            f"WINDOWS VERIFY REQUEST: osnova-gmbh/board@feat/win-smoke {'b' * 40} mode=smoke\n"
        )
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].repo, "osnova-gmbh/board")
        self.assertEqual(parsed[0].branch, "feat/win-fix")
        self.assertEqual(parsed[0].sha, sha)
        self.assertEqual(parsed[0].tests, ("tests/test_dual_environment_workflow.py", "tests/test_windows_codex_restart.py"))
        self.assertEqual(parsed[1].mode, "smoke")

        writable = self.cloud.native_text("T9", self.store.state["threads"]["T9"], "work", "sid-1", read_only=False)
        readonly = self.cloud.native_text("T9", self.store.state["threads"]["T9"], "read", "sid-1", read_only=True)
        self.assertIn(self.cloud.WIN_VERIFY_RULE, writable)
        self.assertNotIn(self.cloud.WIN_VERIFY_RULE, readonly)

    def test_refuses_main_checkout_shared_git_dir_port_7820_and_unsafe_inputs(self) -> None:
        sha = self._push_cloud_branch("feat/safe-check", {"scripts/board_env.py": "PORT = 7821\n# ok\n"})

        # Main checkout itself is refused.
        rec_main = self.wv.verify_branch("T9", "osnova-gmbh/board", "feat/safe-check", sha, staging=self.main_repo)
        self.assertEqual(rec_main["status"], "refused")
        self.assertIn("Main checkout", rec_main["reason"])

        # A linked worktree anchored to Main shares Main's git-common-dir and is refused.
        main_wt = self.data / "linked-from-main"
        _git(self.main_repo, "worktree", "add", "--detach", str(main_wt), self.base_sha)
        try:
            rec_shared = self.wv.verify_branch("T9", "osnova-gmbh/board", "feat/safe-check", sha, staging=main_wt)
            self.assertEqual(rec_shared["status"], "refused")
            self.assertIn("shares git storage", rec_shared["reason"])
        finally:
            _git(self.main_repo, "worktree", "remove", "--force", str(main_wt))

        # A staging directory whose .env targets Main port 7820 is refused.
        (self.staging_repo / ".env").write_text("BOARD_PORT=7820\n", encoding="utf-8")
        try:
            rec_port = self.wv.verify_branch("T9", "osnova-gmbh/board", "feat/safe-check", sha)
            self.assertEqual(rec_port["status"], "refused")
            self.assertIn("7820", rec_port["reason"])
        finally:
            (self.staging_repo / ".env").write_text("BOARD_PORT=7821\n", encoding="utf-8")

        # Protected branches, foreign repos, wrong SHA, and unsafe test paths fail closed.
        self.assertEqual(self.wv.verify_branch("T9", "osnova-gmbh/board", "main", sha)["status"], "refused")
        self.assertEqual(self.wv.verify_branch("T9", "osnova-gmbh/other", "feat/safe-check", sha)["status"], "refused")
        self.assertEqual(self.wv.verify_branch("T9", "osnova-gmbh/board", "feat/safe-check", "0" * 40)["status"], "refused")
        rec_bad_test = self.wv.verify_branch(
            "T9", "osnova-gmbh/board", "feat/safe-check", sha, tests=("../escape.py",)
        )
        self.assertEqual(rec_bad_test["status"], "refused")
        self.assertTrue(rec_bad_test["worktreeCleaned"])

        # Non-Windows host refuses when allow_non_windows is false (on Linux CI).
        if sys.platform != "win32":
            with patch.dict(os.environ, {"BOARD_WIN_VERIFY_ALLOW_NON_WINDOWS": "0"}):
                rec_plat = self.wv.verify_branch("T9", "osnova-gmbh/board", "feat/safe-check", sha)
                self.assertEqual(rec_plat["status"], "refused")
                self.assertIn("not Windows", rec_plat["reason"])

        self._assert_checkouts_unmutated()

    def test_explicit_signal_runs_detached_worktree_cleans_up_and_hands_back_pass_receipt(self) -> None:
        live_data = str(self.data)
        sha = self._push_cloud_branch(
            "feat/win-env-pass",
            {
                "scripts/board_env.py": "PORT = 7821\nSTAGING_TAG = 'v2'\n",
                "tests/test_dual_environment_workflow.py": (
                    "import os\n"
                    "from scripts import board_env\n\n"
                    "def test_staging_isolated_from_live_board_data():\n"
                    "    assert board_env.STAGING_TAG == 'v2'\n"
                    f"    assert os.environ['BOARD_DATA'] != {live_data!r}\n"
                    "    assert os.environ['BOARD_SELF_UPDATE'] == '0'\n"
                ),
            },
            msg="update board_env for staging",
        )
        msg = {
            "id": "m-pass-1",
            "thread": "T9",
            "state": "answered",
            "answer": (
                "Pushed branch feat/win-env-pass.\n"
                f"WINDOWS VERIFY REQUEST: osnova-gmbh/board@feat/win-env-pass {sha}\n"
                "DONE: updated board_env\nLEFT: Windows staging verification\nNEEDS YOU: nothing\nGOAL REACHED: no"
            ),
        }
        with self.store.lock:
            self.store.state["messages"].append(msg)
            triggered = self.wv.handle("T9", msg)
        self.assertTrue(triggered)
        self.assertTrue(msg.get("winVerifyAsked"))

        _wait_for(lambda: self.store.state["threads"]["T9"].get("waitingWinVerify") is None and bool(self.started_runs))

        thread = self.store.state["threads"]["T9"]
        receipt = thread["winVerify"]
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["sha"], sha)
        self.assertEqual(receipt["branch"], "feat/win-env-pass")
        self.assertTrue(receipt["worktreeCleaned"])
        self.assertTrue(receipt["detection"]["required"])
        self.assertIn("scripts/board_env.py", receipt["detection"]["paths"])
        self.assertEqual(receipt["selectedTests"], ["tests/test_dual_environment_workflow.py"])
        self.assertTrue(thread["winVerifyBySha"][sha]["ok"])

        # Receipt JSONL persisted to disk and decision logged.
        jsonl_path = self.data / "win-verify" / "T9.jsonl"
        self.assertTrue(jsonl_path.is_file())
        records = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(records[-1]["sha"], sha)
        self.assertTrue(any(d.get("decision") == "win-verify-passed" and d.get("sha") == sha for d in self.store.recent_decisions("T9")))

        # Structured PASS receipt enqueued back to the originating cloud thread.
        enqueued_tid, enqueued_msg = self.started_runs[-1]
        self.assertEqual(enqueued_tid, "T9")
        self.assertEqual(enqueued_msg.get("orch_kind"), "win-verify")
        self.assertIn("WINDOWS VERIFY RECEIPT: PASS", enqueued_msg["text"])
        self.assertIn(f"sha: {sha}", enqueued_msg["text"])
        self.assertIn("worktree_cleaned: true", enqueued_msg["text"])

        self._assert_checkouts_unmutated()

    def test_failed_verification_hands_back_fail_receipt_and_blocks_cloudmerge_until_fixed(self) -> None:
        bad_sha = self._push_cloud_branch(
            "feat/win-acl-fix",
            {
                "scripts/restart-when-idle.ps1": "# broken restart script\n",
                "tests/test_dual_environment_workflow.py": (
                    "def test_windows_restart_regression():\n"
                    "    assert 1 == 2, 'simulated windows restart failure'\n"
                ),
            },
            msg="broken restart script",
        )
        self.own.record("T9", "git switch -c feat/win-acl-fix")
        self.own.record_pushed("T9", "git push -u origin feat/win-acl-fix")

        msg = {
            "id": "m-fail-1",
            "thread": "T9",
            "state": "answered",
            "answer": f"WINDOWS VERIFY REQUEST: osnova-gmbh/board@feat/win-acl-fix {bad_sha}\n",
        }
        with self.store.lock:
            self.store.state["messages"].append(msg)
            self.assertTrue(self.wv.handle("T9", msg))

        _wait_for(lambda: self.store.state["threads"]["T9"].get("waitingWinVerify") is None and bool(self.started_runs))
        fail_receipt = self.store.state["threads"]["T9"]["winVerify"]
        self.assertFalse(fail_receipt["ok"])
        self.assertEqual(fail_receipt["status"], "failed")
        self.assertTrue(fail_receipt["worktreeCleaned"])
        self.assertEqual(fail_receipt["exitCode"], 1)

        _, fail_msg = self.started_runs[-1]
        self.assertIn("WINDOWS VERIFY RECEIPT: FAIL", fail_msg["text"])
        self.assertIn("simulated windows restart failure", fail_msg["text"])
        self.assertIn("worktree_cleaned: true", fail_msg["text"])

        # Cloud merge gate blocks merging the failed head SHA.
        policy_path = self.data / "policy.json"
        policy_path.write_text(
            json.dumps({"preset": "strict", "repo_rules": [{"repo": "osnova-gmbh/board", "allow": ["admin-merge"]}]}),
            encoding="utf-8",
        )
        self.enterContext(patch.dict(os.environ, {"BOARD_POLICY": str(policy_path)}))
        pr_info = {
            "state": "OPEN",
            "headRefName": "feat/win-acl-fix",
            "headRefOid": bad_sha,
            "isCrossRepository": False,
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [{"name": "tests", "conclusion": "SUCCESS"}],
            "mergeCommit": {"oid": bad_sha},
        }
        mutations: list[list[str]] = []

        def fake_gh(args, cwd, timeout):
            if args[:2] == ["pr", "view"]:
                return 0, json.dumps(pr_info), ""
            if args[:2] == ["api", "repos/osnova-gmbh/board"]:
                return 0, json.dumps({"default_branch": "main"}), ""
            if args[:2] == ["api", "repos/osnova-gmbh/board/branches/main"]:
                return 0, json.dumps({"protected": True}), ""
            if args[0] == "api" and "/compare/" in args[1]:
                return 0, json.dumps({"behind_by": 0}), ""
            return 0, "{}", ""

        self.enterContext(patch.object(self.ghcalls, "RUNNER", fake_gh))
        self.enterContext(patch.object(self.cm, "RUN", lambda args, cwd: (mutations.append(args), (0, "merged"))[1]))

        blocked = self.cm.request("T9", "osnova-gmbh/board", 77, bad_sha)
        self.assertFalse(blocked["ok"])
        self.assertIn("Windows staging verification failed", blocked["reason"])
        self.assertEqual(mutations, [])

        # Push a fix, verify on staging -> PASS -> cloudmerge now succeeds!
        good_sha = self._push_cloud_branch(
            "feat/win-acl-fix",
            {
                "scripts/restart-when-idle.ps1": "# fixed restart script\n",
                "tests/test_dual_environment_workflow.py": "def test_windows_restart_regression():\n    assert 2 == 2\n",
            },
            msg="fix restart script",
        )
        pr_info["headRefOid"] = good_sha
        pr_info["mergeCommit"] = {"oid": good_sha}

        # Before verifying good_sha, merge gate still refuses unverified Windows changes.
        unverified = self.cm.request("T9", "osnova-gmbh/board", 77, good_sha)
        self.assertFalse(unverified["ok"])
        self.assertIn("no passing Windows staging verification receipt", unverified["reason"])
        self.assertEqual(mutations, [])

        # Verify good_sha in detached staging worktree -> PASS -> merge allowed.
        pass_rec = self.wv.verify_branch("T9", "osnova-gmbh/board", "feat/win-acl-fix", good_sha)
        self.assertTrue(pass_rec["ok"])
        self.wv.record_receipt("T9", pass_rec)

        merged = self.cm.request("T9", "osnova-gmbh/board", 77, good_sha)
        self.assertTrue(merged["ok"], merged)
        self.assertEqual(len(mutations), 1)
        self._assert_checkouts_unmutated()

    def test_auto_trigger_runs_on_windows_diff_and_skips_non_windows_diff(self) -> None:
        # 1) Non-Windows branch with GOAL REACHED: yes -> auto-check skips pytest cleanly.
        self._push_cloud_branch("feat/docs-only", {"README.md": "# docs update\n"}, msg="docs only")
        self.own.record("T9", "git switch -c feat/docs-only")
        self.own.record_pushed("T9", "git push -u origin feat/docs-only")
        decided: list[str] = []
        from board import decisions
        self.enterContext(patch.object(decisions, "decide_next", side_effect=lambda tid, *_a, **_kw: decided.append(tid)))

        msg_docs = {
            "id": "m-docs-1",
            "thread": "T9",
            "state": "answered",
            "answer": "Updated README.\nDONE: docs updated\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes",
        }
        with self.store.lock:
            self.store.state["messages"].append(msg_docs)
            self.assertTrue(self.wv.handle("T9", msg_docs))
        _wait_for(lambda: self.store.state["threads"]["T9"].get("waitingWinVerify") is None and bool(decided))
        self.assertEqual(decided, ["T9"])
        self.assertNotIn("winVerify", self.store.state["threads"]["T9"])
        self.assertEqual(self.started_runs, [])

        # 2) Windows-code diff branch (sys.platform == 'win32') with GOAL REACHED: yes -> auto-triggers verification!
        win_sha = self._push_cloud_branch(
            "feat/win-auto-diff",
            {
                "board/helper.py": (
                    "import sys\n"
                    "def mode() -> str:\n"
                    "    return 'win' if sys.platform == 'win32' else 'posix'\n"
                ),
                "tests/test_helper.py": (
                    "from board import helper\n"
                    "def test_mode_returns_string():\n"
                    "    assert helper.mode() in ('win', 'posix')\n"
                ),
            },
            msg="add win32 branch in helper",
        )
        self.own.record("T9", "git switch -c feat/win-auto-diff")
        self.own.record_pushed("T9", "git push -u origin feat/win-auto-diff")

        msg_win = {
            "id": "m-auto-win-1",
            "thread": "T9",
            "state": "answered",
            "answer": "Finished helper.\nDONE: added win32 handling\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes",
        }
        with self.store.lock:
            self.store.state["messages"].append(msg_win)
            self.assertTrue(self.wv.handle("T9", msg_win))
        _wait_for(lambda: self.store.state["threads"]["T9"].get("waitingWinVerify") is None and bool(self.started_runs))
        rec = self.store.state["threads"]["T9"]["winVerify"]
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["trigger"], "auto")
        self.assertEqual(rec["sha"], win_sha)
        self.assertIn("win32-platform", rec["detection"]["markers"])
        self.assertIn("WINDOWS VERIFY RECEIPT: PASS", self.started_runs[-1][1]["text"])
        self._assert_checkouts_unmutated()

    def test_timeout_terminates_runner_and_cleans_detached_worktree(self) -> None:
        sha = self._push_cloud_branch(
            "feat/win-timeout",
            {
                "scripts/board_env.py": "PORT = 7821\n",
                "tests/test_dual_environment_workflow.py": (
                    "import time\n"
                    "def test_hangs_past_bound():\n"
                    "    time.sleep(30)\n"
                ),
            },
            msg="hanging staging test",
        )
        with patch.object(self.wv, "MIN_TIMEOUT_S", 1), patch.dict(os.environ, {"BOARD_WIN_VERIFY_TIMEOUT_S": "1"}):
            rec = self.wv.verify_branch("T9", "osnova-gmbh/board", "feat/win-timeout", sha)
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["status"], "timeout")
        self.assertTrue(rec["worktreeCleaned"])
        self.assertIn("timed out", rec["reason"])
        self._assert_checkouts_unmutated()

    def test_http_api_waiting_projection_round_state_and_startup_recovery(self) -> None:
        fail_sha = self._push_cloud_branch(
            "feat/http-round-check",
            {
                "scripts/board_env.py": "PORT = 7821\n",
                "tests/test_dual_environment_workflow.py": "def test_http_round_fail():\n    assert False, 'boom-on-staging'\n",
            },
            msg="failing staging test for http/round",
        )

        self.start_server()

        def req(path: str, body: dict | None = None, *, expected: int = 200) -> dict:
            _, raw = self.request(path, body, expected=expected)
            return json.loads(raw.decode("utf-8"))

        # Unknown thread -> 404; protected branch -> 400.
        req("/api/threads/win-verify?thread=NOPE", expected=404)
        req("/api/threads/win-verify", {"thread": "T9", "repo": "osnova-gmbh/board", "branch": "main"}, expected=400)

        # While waitingWinVerify is active: board_tab == waiting, stops == wait/win-verify, rounds skips thread.
        with self.store.lock:
            self.store.state["threads"]["T9"]["waitingWinVerify"] = {
                "id": "wv-inflight",
                "repo": "osnova-gmbh/board",
                "branch": "feat/http-round-check",
                "sha": fail_sha,
                "trigger": "api",
                "startedAt": self.store.now(),
            }
            self.store.state["threads"]["T9"]["status"] = "need"
        page = req("/api/state", expected=200)
        self.assertEqual(page["threads"]["T9"]["tab"], "waiting")
        self.assertEqual(page["threads"]["T9"]["effective"]["blocker"], "wait")
        self.assertEqual(page["threads"]["T9"]["effective"]["kind"], "win-verify")
        self.assertEqual([item["thread"] for item in self.rounds.attention()], [])

        # Startup reconciliation clears any stranded waitingWinVerify left by a crash/restart.
        self.app.reconcile_startup_state(self.store.state, set())
        self.assertNotIn("waitingWinVerify", self.store.state["threads"]["T9"])

        # Trigger real verification over HTTP with notify=False so the failed receipt leaves T9 idle for rounds.
        post_body = req(
            "/api/threads/win-verify",
            {
                "thread": "T9",
                "repo": "osnova-gmbh/board",
                "branch": "feat/http-round-check",
                "sha": fail_sha,
                "notify": False,
            },
            expected=202,
        )
        self.assertTrue(post_body["ok"])

        def done() -> bool:
            data = req("/api/threads/win-verify?thread=T9", expected=200)
            return data.get("waiting") is None and isinstance(data.get("latest"), dict) and data["latest"].get("sha") == fail_sha

        _wait_for(done)
        view = req("/api/threads/win-verify?thread=T9", expected=200)
        self.assertTrue(view["configured"])
        self.assertFalse(view["latest"]["ok"])
        self.assertEqual(view["latest"]["status"], "failed")
        self.assertTrue(view["latest"]["worktreeCleaned"])

        # ORCH review rounds now surface the failed Windows staging verification receipt!
        items = self.rounds.attention()
        t9_items = [it for it in items if it["thread"] == "T9"]
        self.assertEqual(len(t9_items), 1, items)
        self.assertIn("win-verify", t9_items[0]["kinds"])
        self.assertIn("Windows staging verification failed", t9_items[0]["line"])
        self.assertIn("feat/http-round-check", t9_items[0]["line"])

        self._assert_checkouts_unmutated()


if __name__ == "__main__":
    unittest.main()
