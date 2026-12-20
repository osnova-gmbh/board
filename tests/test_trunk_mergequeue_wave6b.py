"""Wave 6B queue configuration, GitHub interactions and policy."""
import fnmatch
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

import yaml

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


def _eval_checks_workflow(workflow_doc: dict, *, event_name: str, head_ref: str = "",
                          ref_branch: str = "", base_ref: str = "main", ui_changed: bool = False, windows_changed: bool = False) -> dict:
    """Evaluate checks.yml trigger matching, concurrency cancellation, and job/status names."""
    triggers: dict[str, Any] = workflow_doc["on"] if "on" in workflow_doc else workflow_doc[True]
    triggered = False
    if event_name == "push":
        branches = (triggers.get("push") or {}).get("branches") or []
        triggered = any(fnmatch.fnmatch(ref_branch, pat) for pat in branches)
    elif event_name == "pull_request" and "pull_request" in triggers:
        pr_cfg = triggers.get("pull_request")
        branches = (pr_cfg.get("branches") or []) if isinstance(pr_cfg, dict) else []
        triggered = True if not branches else any(fnmatch.fnmatch(base_ref, pat) for pat in branches)
    elif event_name in triggers:
        triggered = True
    if not triggered:
        return {"triggered": False, "cancel_in_progress": False, "statuses": []}

    def eval_bool(expr: str) -> bool:
        e = expr.strip()
        if e.startswith("${{") and e.endswith("}}"):
            e = e[3:-2].strip()
        if e.startswith("(") and e.endswith(")"):
            return eval_bool(e[1:-1])
        # Split top-level || / && outside parentheses so expressions like `always() && (a || b)` parse accurately.
        for op, fn in (("||", any), ("&&", all)):
            depth = 0
            parts = []
            start = 0
            i = 0
            while i < len(e):
                ch = e[i]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif depth == 0 and e[i:i + 2] == op:
                    parts.append(e[start:i])
                    start = i + 2
                    i += 1
                i += 1
            if parts:
                parts.append(e[start:])
                return fn(eval_bool(part) for part in parts)
        if e.startswith("!"):
            return not eval_bool(e[1:])
        if e == "always()":
            return True
        if e == "github.event_name == 'pull_request'":
            return event_name == "pull_request"
        if e == "github.event_name != 'pull_request'":
            return event_name != "pull_request"
        if e == "startsWith(github.head_ref, 'trunk-merge/')":
            return head_ref.startswith("trunk-merge/")
        if e == "needs.lint.outputs.ui == 'true'":
            return ui_changed
        if e == "needs.lint.outputs.windows == 'true'":
            return windows_changed
        raise AssertionError(f"Unsupported expression token in checks.yml: {e!r}")

    cancel_expr = str(workflow_doc["concurrency"]["cancel-in-progress"])
    cancel_in_progress = eval_bool(cancel_expr)

    jobs = workflow_doc["jobs"]
    statuses = ["lint"]
    ui_if = str(jobs["ui-gate"]["if"])
    if eval_bool(ui_if):
        statuses.append("ui-gate")

    for gate_key in ("tests-ubuntu", "tests-windows"):
        gate_job = jobs[gate_key]
        gate_if = gate_job.get("if")
        if gate_if is None or eval_bool(str(gate_if)):
            statuses.append(str(gate_job.get("name") or gate_key))
    return {"triggered": True, "cancel_in_progress": cancel_in_progress, "statuses": statuses}


class Queue(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, BOARD_MERGE_QUEUE="", BOARD_TRUNK_DIRECT="", GH_REPO="", GH_HOST=""))
        self.settings = DATA / "settings.json"
        self.settings.write_text("{}", encoding="utf-8")
        self.enterContext(patch.object(config, "SETTINGS_FILE", self.settings))
        mergequeue._receipts_file().unlink(missing_ok=True)
        self.info: dict[str, Any] = {
            "state": "OPEN", "headRefName": "feat/mine", "headRefOid": HEAD, "baseRefName": "main",
            "isCrossRepository": False, "mergeCommit": {"oid": "b" * 40}, "comments": [],
            "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}],
        }
        self.calls: list[list[str]] = []
        self._comment_seq = 0

    def view(self, args: list[str], cwd: str) -> dict[str, Any]:
        if args[0] == "pr":
            return self.info
        if "/compare/" in args[1]:
            return {"behind_by": 0}
        return {"default_branch": "main", "protected": True}

    def gh_run(self, args: list[str], cwd: str) -> tuple[int, str]:
        self.calls.append(args)
        if args[1] == "comment":
            self._comment_seq += 1
            url = f"https://github.com/{REPO}/pull/12#issuecomment-{self._comment_seq}"
            self.info["comments"].append({
                "id": f"IC_{self._comment_seq}",
                "url": url,
                "author": {"login": "owner"},
                "body": args[-1],
                "createdAt": "2026-01-03T00:00:00Z",
            })
            return 0, url + "\n"
        return 0, ""

    def land(self, mode: str | None = None, sha: str = HEAD) -> dict[str, Any]:
        return mergequeue.land(REPO, 12, sha, str(DATA), run=self.gh_run, view=self.view, mode=mode)

    def test_workflow(self) -> None:
        workflow_path = ROOT / ".github/workflows/checks.yml"
        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertFalse((ROOT / "scripts" / "check_merge_losses.py").exists())
        self.assertNotIn("  merge-losses:", workflow)

        doc = yaml.safe_load(workflow)
        self.assertIsInstance(doc, dict)
        triggers = doc.get("on") if "on" in doc else doc[True]
        self.assertIn("push", triggers)
        self.assertEqual(set((triggers["push"] or {}).get("branches") or []), {"main", "staging"})
        self.assertIn("pull_request", triggers)
        self.assertEqual(set((triggers["pull_request"] or {}).get("branches") or []), {"main", "staging"})
        self.assertIn("merge_group", triggers)
        self.assertIn("workflow_dispatch", triggers)

        shard_job = doc["jobs"]["tests-ubuntu-shard"]
        self.assertEqual(shard_job.get("name"), "tests-ubuntu-shard (${{ matrix.shard }}/3)")
        self.assertEqual(shard_job["runs-on"], "ubuntu-latest")
        self.assertNotIn("needs", shard_job)
        self.assertEqual(shard_job["strategy"]["matrix"]["shard"], [1, 2, 3])
        self.assertFalse(shard_job["strategy"]["fail-fast"])
        shard_cmd = "\n".join(str(step.get("run", "")) for step in shard_job["steps"])
        self.assertIn("scripts/test_shard.py", shard_cmd)
        self.assertIn("--total 3", shard_cmd)
        self.assertIn("--run", shard_cmd)
        self.assertIn("pytest-xdist", shard_cmd)
        self.assertIn("-n auto", shard_cmd)
        self.assertIn("--dist loadfile", shard_cmd)
        self.assertIn("--no-loadscope-reorder", shard_cmd)

        ubuntu_gate = doc["jobs"]["tests-ubuntu"]
        self.assertEqual(ubuntu_gate.get("name"), "tests (ubuntu-latest)")
        self.assertEqual(ubuntu_gate.get("needs"), "tests-ubuntu-shard")
        self.assertIn("always()", str(ubuntu_gate.get("if")))
        ubuntu_step = ubuntu_gate["steps"][0]
        self.assertEqual(ubuntu_step.get("if"), "needs.tests-ubuntu-shard.result != 'success'")
        self.assertEqual(ubuntu_step.get("run"), "exit 1")

        # Trunk/merge_group/workflow_dispatch keep the named `tests (windows-latest)` blocking status via a
        # path-filtered Windows-critical smoke suite (~1m), while full Windows coverage runs in nightly-windows.yml.
        self.assertNotIn("tests-windows-shard", doc["jobs"])
        win_smoke_job = doc["jobs"]["tests-windows"]
        self.assertEqual(win_smoke_job.get("name"), "tests (windows-latest)")
        self.assertEqual(win_smoke_job["runs-on"], "windows-latest")
        self.assertEqual(win_smoke_job.get("needs"), "lint")
        win_smoke_cmd = "\n".join(str(step.get("run", "")) for step in win_smoke_job["steps"])
        self.assertIn("scripts/test_shard.py", win_smoke_cmd)
        self.assertIn("--windows-smoke", win_smoke_cmd)
        self.assertIn("--run", win_smoke_cmd)
        self.assertIn("pytest-xdist", win_smoke_cmd)
        self.assertIn("-n auto", win_smoke_cmd)
        self.assertIn("--dist loadfile", win_smoke_cmd)
        self.assertIn("--no-loadscope-reorder", win_smoke_cmd)

        ui_gate_cmd = "\n".join(str(step.get("run", "")) for step in doc["jobs"]["ui-gate"]["steps"])
        self.assertIn("pytest-xdist", ui_gate_cmd)
        self.assertIn("-n auto", ui_gate_cmd)

        # Real shard script partitions every non-browser test file disjointly in LPT order and lists valid smoke files.
        import subprocess
        expected_files = sorted(
            p.relative_to(ROOT).as_posix()
            for p in (ROOT / "tests").rglob("*.py")
            if not any(part in {"browser", "fixtures", "__pycache__"} for part in p.relative_to(ROOT / "tests").parts[:-1])
            and (p.name.startswith("test_") or p.name.endswith("_test.py"))
        )
        for total, expected_heads in (
            (2, ["tests/test_followups_http.py", "tests/test_policy_hook.py"]),
            (3, ["tests/test_followups_http.py", "tests/test_policy_hook.py", "tests/test_restart_keeps_timers.py"]),
            (4, ["tests/test_followups_http.py", "tests/test_policy_hook.py",
                 "tests/test_restart_keeps_timers.py", "tests/test_status_and_routing.py"]),
        ):
            shards = []
            for idx in range(1, total + 1):
                proc = subprocess.run(
                    [sys.executable, "-I", str(ROOT / "scripts/test_shard.py"), "--shard", str(idx), "--total", str(total)],
                    cwd=ROOT, check=True, capture_output=True, text=True,
                )
                files = [line for line in proc.stdout.splitlines() if line.strip()]
                self.assertTrue(files)
                shards.append(files)
            all_from_shards = [f for bucket in shards for f in bucket]
            self.assertEqual(len(all_from_shards), len(set(all_from_shards)))
            self.assertEqual(sorted(all_from_shards), expected_files)
            self.assertEqual([bucket[0] for bucket in shards], expected_heads)
        smoke_proc = subprocess.run(
            [sys.executable, "-I", str(ROOT / "scripts/test_shard.py"), "--windows-smoke"],
            cwd=ROOT, check=True, capture_output=True, text=True,
        )
        smoke_files = [line for line in smoke_proc.stdout.splitlines() if line.strip()]
        self.assertGreaterEqual(len(smoke_files), 10)
        self.assertEqual(len(smoke_files), len(set(smoke_files)))
        self.assertTrue(set(smoke_files).issubset(set(expected_files)))
        for required_smoke in (
            "tests/test_self_cleanup.py",
            "tests/test_durability_wave3a.py",
            "tests/test_save_when_state_is_held.py",
            "tests/test_cloud_transport_encoding.py",
            "tests/test_local_worktree.py",
            "tests/test_trunk_mergequeue_wave6b.py",
        ):
            self.assertIn(required_smoke, smoke_files)
        for bad_args in (
            ["--shard", "4", "--total", "3"],
            ["--shard", "3", "--total", "2"],
            ["--windows-smoke", "--shard", "1", "--total", "3"],
        ):
            bad = subprocess.run(
                [sys.executable, "-I", str(ROOT / "scripts/test_shard.py"), *bad_args],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertNotEqual(bad.returncode, 0)

        trunk_cfg = yaml.safe_load((ROOT / ".trunk/trunk.yaml").read_text(encoding="utf-8"))
        required_statuses = trunk_cfg["merge"]["required_statuses"]
        self.assertEqual(required_statuses, ["lint", "ui-gate", "tests (ubuntu-latest)", "tests (windows-latest)"])

        # Trunk creates temporary draft PRs on trunk-merge/pr-*; push to trunk-merge/** must NOT trigger,
        # while push to both staging and main runs all required statuses without cancelling in progress.
        trunk_branch = "trunk-merge/pr-580/11111111-2222-3333-4444-555555555555"
        push_trunk = _eval_checks_workflow(doc, event_name="push", ref_branch=trunk_branch)
        self.assertFalse(push_trunk["triggered"])
        for push_branch in ("main", "staging"):
            push_res = _eval_checks_workflow(doc, event_name="push", ref_branch=push_branch)
            self.assertTrue(push_res["triggered"], push_branch)
            self.assertFalse(push_res["cancel_in_progress"], push_branch)
            self.assertEqual(set(push_res["statuses"]), set(required_statuses), push_branch)

        # Trunk temporary PR runs path filtering so docs/backend PRs skip UI/Windows jobs without cancelling.
        pr_trunk = _eval_checks_workflow(doc, event_name="pull_request", head_ref=trunk_branch, base_ref="main", ui_changed=False, windows_changed=False)
        self.assertTrue(pr_trunk["triggered"])
        self.assertFalse(pr_trunk["cancel_in_progress"])
        self.assertEqual(pr_trunk["statuses"], ["lint", "tests (ubuntu-latest)"])

        pr_trunk_ui = _eval_checks_workflow(doc, event_name="pull_request", head_ref=trunk_branch, base_ref="main", ui_changed=True, windows_changed=False)
        self.assertEqual(pr_trunk_ui["statuses"], ["lint", "ui-gate", "tests (ubuntu-latest)"])

        pr_trunk_win = _eval_checks_workflow(doc, event_name="pull_request", head_ref=trunk_branch, base_ref="main", ui_changed=False, windows_changed=True)
        self.assertEqual(pr_trunk_win["statuses"], ["lint", "tests (ubuntu-latest)", "tests (windows-latest)"])

        # Regular PRs targeting staging and main keep path filtering and cancel superseded runs.
        for base_ref in ("staging", "main"):
            pr_docs = _eval_checks_workflow(doc, event_name="pull_request", head_ref="feat/docs-only", base_ref=base_ref, ui_changed=False)
            self.assertTrue(pr_docs["triggered"], base_ref)
            self.assertTrue(pr_docs["cancel_in_progress"], base_ref)
            self.assertEqual(pr_docs["statuses"], ["lint", "tests (ubuntu-latest)"], base_ref)

            pr_ui = _eval_checks_workflow(doc, event_name="pull_request", head_ref="feat/ui", base_ref=base_ref, ui_changed=True)
            self.assertEqual(pr_ui["statuses"], ["lint", "ui-gate", "tests (ubuntu-latest)"], base_ref)

        # merge_group and workflow_dispatch run all 4 required statuses without cancelling in progress.
        for ev in ("merge_group", "workflow_dispatch"):
            res = _eval_checks_workflow(doc, event_name=ev)
            self.assertTrue(res["triggered"])
            self.assertFalse(res["cancel_in_progress"])
            self.assertEqual(set(res["statuses"]), set(required_statuses))

        # lint path detection runs on all pull_request events including trunk-merge/**.
        paths_step = next(step for step in doc["jobs"]["lint"]["steps"] if step.get("id") == "paths")
        self.assertEqual(paths_step["if"], "github.event_name == 'pull_request'")

        # docs/merge-queue.md stays aligned with .trunk/trunk.yaml required statuses.
        merge_queue_doc = (ROOT / "docs/merge-queue.md").read_text(encoding="utf-8")
        for status_name in required_statuses:
            self.assertIn(f"`{status_name}`", merge_queue_doc)

        # Nightly Windows suite remains intact alongside Trunk/main Windows coverage.
        nightly_path = ROOT / ".github/workflows/nightly-windows.yml"
        self.assertTrue(nightly_path.is_file())
        nightly = yaml.safe_load(nightly_path.read_text(encoding="utf-8"))
        nightly_triggers = nightly.get("on") if "on" in nightly else nightly[True]
        self.assertEqual(nightly_triggers["schedule"], [{"cron": "0 3 * * *"}])
        self.assertIn("workflow_dispatch", nightly_triggers)
        win_job = nightly["jobs"]["tests"]
        self.assertEqual(win_job["runs-on"], "windows-latest")
        win_cmd = "\n".join(str(step.get("run", "")) for step in win_job["steps"])
        self.assertIn("--with pydantic", win_cmd)
        self.assertIn("--with tzdata", win_cmd)
        self.assertIn("pytest-xdist", win_cmd)
        self.assertIn("-n auto", win_cmd)
        self.assertIn("--dist loadfile", win_cmd)
        self.assertIn("--no-loadscope-reorder", win_cmd)
        self.assertIn("--ignore=tests/browser", win_cmd)

        # Keep pytest collection scheduling in tests/conftest.py aligned with scripts/test_shard.py WEIGHTS.
        import importlib.util
        spec = importlib.util.spec_from_file_location("test_shard_mod", ROOT / "scripts/test_shard.py")
        assert spec and spec.loader
        shard_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(shard_mod)
        expected_rank = {
            pathlib.Path(path).name: idx
            for idx, path in enumerate(sorted(shard_mod.WEIGHTS, key=lambda p: (-shard_mod.WEIGHTS[p], p)))
        }
        conftest_mod = sys.modules.get("tests.conftest") or sys.modules.get("conftest")
        if conftest_mod is None:
            import tests.conftest as conftest_mod
        self.assertEqual(conftest_mod._SLOW_FILE_RANK, expected_rank)

    def test_configuration(self) -> None:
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

    def test_trunk_direct_configuration(self) -> None:
        # 1. Repo mode "trunk-direct" (and underscore alias "trunk_direct")
        self.settings.write_text(
            json.dumps({"merge_queue": {"default": "direct", "repos": {REPO: "trunk-direct"}}}),
            encoding="utf-8",
        )
        self.assertEqual(mergequeue.mode_for(REPO), "trunk-direct")
        self.assertEqual(mergequeue.mode_for(REPO.upper()), "trunk-direct")
        self.assertEqual(mergequeue.mode_for("other/project"), "direct")
        self.assertTrue(mergequeue.trunk_direct_for(REPO))
        self.assertFalse(mergequeue.trunk_direct_for("other/project"))

        self.assertEqual(mergequeue.mode_for(REPO, {"merge_queue": "trunk_direct"}), "trunk-direct")

        # 2. Boolean trunk_direct under merge_queue applies to Trunk repos only
        cfg_bool = {"merge_queue": {"default": "direct", "repos": {REPO: "trunk", "other/gh": "github"}, "trunk_direct": True}}
        self.assertEqual(mergequeue.mode_for(REPO, cfg_bool), "trunk-direct")
        self.assertEqual(mergequeue.mode_for("other/gh", cfg_bool), "github")
        self.assertEqual(mergequeue.mode_for("other/direct", cfg_bool), "direct")

        # 3. Dict trunk_direct under merge_queue (per-repo selection + default)
        cfg_dict = {
            "merge_queue": {
                "default": "trunk",
                "trunk_direct": {"default": False, "repos": {REPO: True}},
            }
        }
        self.assertEqual(mergequeue.mode_for(REPO, cfg_dict), "trunk-direct")
        self.assertEqual(mergequeue.mode_for(REPO.upper(), cfg_dict), "trunk-direct")
        self.assertEqual(mergequeue.mode_for("other/project", cfg_dict), "trunk")

        cfg_dict_opt_out = {
            "merge_queue": {
                "default": "trunk",
                "trunk_direct": {"default": True, "repos": {"other/project": False}},
            }
        }
        self.assertEqual(mergequeue.mode_for(REPO, cfg_dict_opt_out), "trunk-direct")
        self.assertEqual(mergequeue.mode_for("other/project", cfg_dict_opt_out), "trunk")

        # 4. Top-level trunk_direct fallback with string merge_queue
        self.assertEqual(mergequeue.mode_for(REPO, {"merge_queue": "trunk", "trunk_direct": True}), "trunk-direct")
        self.assertEqual(
            mergequeue.mode_for(REPO, {"merge_queue": "trunk", "trunk_direct": {"default": False, "repos": {REPO: True}}}),
            "trunk-direct",
        )

        # 5. BOARD_TRUNK_DIRECT env override (enable and disable)
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk", BOARD_TRUNK_DIRECT="1"):
            self.assertEqual(mergequeue.mode_for(REPO), "trunk-direct")
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk-direct", BOARD_TRUNK_DIRECT="false"):
            self.assertEqual(mergequeue.mode_for(REPO), "trunk")
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="direct", BOARD_TRUNK_DIRECT="true"):
            self.assertEqual(mergequeue.mode_for(REPO), "direct")
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="auto", BOARD_TRUNK_DIRECT="true"):
            self.assertEqual(mergequeue.mode_for(REPO, {"trunk": True}), "trunk-direct")
            self.assertEqual(mergequeue.mode_for(REPO, {}), "direct")
            pr_with_trunk = {"statusCheckRollup": [{"context": "trunk-merge", "state": "SUCCESS"}]}
            self.assertEqual(mergequeue.mode_for(REPO, {}, pr_with_trunk), "trunk-direct")

    def test_invalid_trunk_direct_values_fail_closed(self) -> None:
        invalid_values: tuple[Any, ...] = (None, "disabled", "never", "nope", "fals", "2", 1, 2, ["false"], {"enabled": True})
        for bad in invalid_values:
            with self.subTest(bad=bad):
                cfg_mq = {"merge_queue": {"default": "trunk", "trunk_direct": bad}}
                self.assertEqual(mergequeue.mode_for(REPO, cfg_mq), "trunk")
                self.assertFalse(mergequeue.trunk_direct_for(REPO, cfg_mq))

                cfg_top = {"merge_queue": "trunk", "trunk_direct": bad}
                self.assertEqual(mergequeue.mode_for(REPO, cfg_top), "trunk")
                self.assertFalse(mergequeue.trunk_direct_for(REPO, cfg_top))

                # Invalid per-repo entry (including explicit JSON null) must fail closed even when default is True.
                cfg_repo = {
                    "merge_queue": {
                        "default": "trunk",
                        "trunk_direct": {"default": True, "repos": {REPO: bad}},
                    }
                }
                self.assertEqual(mergequeue.mode_for(REPO, cfg_repo), "trunk")
                self.assertFalse(mergequeue.trunk_direct_for(REPO, cfg_repo))

                cfg_default = {"merge_queue": {"default": "trunk", "trunk_direct": {"default": bad}}}
                self.assertEqual(mergequeue.mode_for(REPO, cfg_default), "trunk")
                self.assertFalse(mergequeue.trunk_direct_for(REPO, cfg_default))

        # Explicit null repo override under merge_queue.repos must also fail closed rather than falling back to default.
        cfg_null_mode = {
            "merge_queue": {
                "default": "trunk-direct",
                "repos": {REPO: None},
            }
        }
        self.assertEqual(mergequeue.mode_for(REPO, cfg_null_mode), "direct")
        self.assertFalse(mergequeue.trunk_direct_for(REPO, cfg_null_mode))
        self.assertEqual(mergequeue.mode_for("other/project", cfg_null_mode), "trunk-direct")
        self.assertTrue(mergequeue.trunk_direct_for("other/project", cfg_null_mode))

        # Invalid non-empty BOARD_TRUNK_DIRECT env value must fail closed even over trunk-direct settings.
        for bad_env in ("disabled", "never", "maybe", "2"):
            with self.subTest(bad_env=bad_env):
                with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk-direct", BOARD_TRUNK_DIRECT=bad_env):
                    self.assertEqual(mergequeue.mode_for(REPO), "trunk")
                    self.assertFalse(mergequeue.trunk_direct_for(REPO))
                with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk", BOARD_TRUNK_DIRECT=bad_env):
                    self.assertEqual(mergequeue.mode_for(REPO, {"merge_queue": {"default": "trunk", "trunk_direct": True}}), "trunk")

    def test_trunk_once_per_head(self) -> None:
        # An unverified historical GitHub comment without a matching head-SHA receipt does not block queueing HEAD.
        self.info["comments"].append({"id": "IC_old", "author": {"login": "owner"}, "body": "/trunk merge", "createdAt": "2026-01-01T00:00:00Z"})
        self.assertEqual(self.land("trunk"), dict(ok=True, queued=True, queue="trunk", commit="", reason=""))
        self.assertTrue(self.land("trunk")["already"])
        self.assertEqual(self.calls, [["pr", "comment", "12", "-R", REPO, "--body", "/trunk merge"]])
        self.info["headRefOid"] = "c" * 40
        self.assertFalse(self.land("trunk")["ok"])
        self.assertEqual(len(self.calls), 1)

    def test_trunk_direct_invocation_and_dedup(self) -> None:
        # Historical PR comment without a receipt for HEAD does not suppress queueing HEAD.
        self.info["comments"].append({"id": "IC_old", "author": {"login": "owner"}, "body": "/trunk merge --direct", "createdAt": "2026-01-01T00:00:00Z"})
        self.settings.write_text(
            json.dumps({
                "merge_queue": {
                    "default": "direct",
                    "repos": {REPO: "trunk"},
                    "trunk_direct": {"default": False, "repos": {REPO: True}},
                }
            }),
            encoding="utf-8",
        )
        res = self.land()
        self.assertEqual(res, dict(ok=True, queued=True, queue="trunk-direct", commit="", reason=""))
        self.assertEqual(self.calls, [["pr", "comment", "12", "-R", REPO, "--body", "/trunk merge --direct"]])
        # Durable SHA receipt on disk recognizes HEAD as already queued in either trunk-direct or trunk mode.
        self.assertTrue(self.land()["already"])
        self.assertTrue(self.land("trunk")["already"])
        self.assertEqual(len(self.calls), 1)

    def test_verifiable_sha_receipts_and_force_push_dedup(self) -> None:
        """Real GitHub PR comments lack headRefOid; deduplication uses exact comment-ID receipts, never timestamps or body markers."""
        head_1 = HEAD
        head_2 = "d" * 40
        head_3 = "e" * 40

        # 0. Unauthenticated external comment with forged SHA marker in body MUST NOT suppress queueing.
        self.info["headRefOid"] = head_1
        self.info["comments"] = [{
            "id": "IC_spoof",
            "url": f"https://github.com/{REPO}/pull/12#issuecomment-999",
            "author": {"login": "external-user"},
            "body": f"/trunk merge --direct\n<!-- board-trunk-sha: {head_1} -->",
            "headRefOid": head_1,
            "createdAt": "2026-01-03T00:00:00Z",
        }]
        first = self.land("trunk-direct", sha=head_1)
        self.assertEqual(first, dict(ok=True, queued=True, queue="trunk-direct", commit="", reason=""))
        self.assertEqual(len(self.calls), 1)
        saved = json.loads(mergequeue._receipts_file().read_text(encoding="utf-8"))
        self.assertEqual(saved[f"{REPO}#12"]["sha"], head_1)
        self.assertEqual(saved[f"{REPO}#12"]["command"], "/trunk merge --direct")
        self.assertEqual(saved[f"{REPO}#12"]["commentId"], "IC_1")
        self.assertEqual(saved[f"{REPO}#12"]["commentUrl"], f"https://github.com/{REPO}/pull/12#issuecomment-1")

        # 1. Repeat for head_1 deduplicates via durable SHA receipt corroborated by exact comment ID IC_1.
        repeat = self.land("trunk-direct", sha=head_1)
        self.assertTrue(repeat["ok"] and repeat["queued"] and repeat.get("already"))
        self.assertEqual(len(self.calls), 1)

        # 2. Force-push / rebase / cherry-pick to head_2 while IC_1 from head_1 remains on GitHub -> MUST queue.
        self.info["headRefOid"] = head_2
        second = self.land("trunk-direct", sha=head_2)
        self.assertTrue(second["ok"] and second["queued"] and not second.get("already"))
        self.assertEqual(len(self.calls), 2)
        saved = json.loads(mergequeue._receipts_file().read_text(encoding="utf-8"))
        self.assertEqual(saved[f"{REPO}#12"]["sha"], head_2)
        self.assertEqual(saved[f"{REPO}#12"]["commentId"], "IC_2")
        self.assertTrue(self.land("trunk-direct", sha=head_2)["already"])
        self.assertEqual(len(self.calls), 2)

        # 3. Deleting the exact submitted comment IC_2 while older Trunk comment IC_1 remains MUST invalidate
        #    the receipt and re-queue head_2 as IC_3.
        self.info["comments"] = [c for c in self.info["comments"] if c["id"] != "IC_2"]
        self.assertTrue(any(c["id"] == "IC_1" for c in self.info["comments"]))
        requeue_deleted = self.land("trunk-direct", sha=head_2)
        self.assertTrue(requeue_deleted["ok"] and requeue_deleted["queued"] and not requeue_deleted.get("already"))
        self.assertEqual(len(self.calls), 3)
        saved = json.loads(mergequeue._receipts_file().read_text(encoding="utf-8"))
        self.assertEqual(saved[f"{REPO}#12"]["commentId"], "IC_3")
        self.assertTrue(self.land("trunk-direct", sha=head_2)["already"])
        self.assertEqual(len(self.calls), 3)

        # 4. Editing IC_3's body to remove the Trunk command while IC_1 remains MUST also invalidate the receipt.
        for comment in self.info["comments"]:
            if comment["id"] == "IC_3":
                comment["body"] = "cancelled"
        requeue_edited = self.land("trunk-direct", sha=head_2)
        self.assertTrue(requeue_edited["ok"] and requeue_edited["queued"] and not requeue_edited.get("already"))
        self.assertEqual(len(self.calls), 4)

        # 5. Legacy/unauthenticated receipt missing commentId/commentUrl/minCommentCount fails closed.
        mergequeue._receipts_file().write_text(
            json.dumps({f"{REPO}#12": {"sha": head_2, "command": "/trunk merge --direct"}}),
            encoding="utf-8",
        )
        requeue_legacy = self.land("trunk-direct", sha=head_2)
        self.assertTrue(requeue_legacy["ok"] and requeue_legacy["queued"] and not requeue_legacy.get("already"))
        self.assertEqual(len(self.calls), 5)

        # 6. Corrupt receipt file fails safely without crashing and queues head_3 cleanly.
        mergequeue._receipts_file().write_text("{not-valid-json", encoding="utf-8")
        self.info["headRefOid"] = head_3
        third = self.land("trunk-direct", sha=head_3)
        self.assertTrue(third["ok"] and third["queued"] and not third.get("already"))
        self.assertEqual(len(self.calls), 6)

        # 7. URL-only stdout receipt (when follow-up view lags) binds to exact issuecomment URL and invalidates on deletion.
        mergequeue._receipts_file().unlink(missing_ok=True)
        head_4 = "f" * 40
        self.info["headRefOid"] = head_4
        older_comment = {
            "id": "IC_old_keep",
            "url": f"https://github.com/{REPO}/pull/12#issuecomment-50",
            "author": {"login": "owner"},
            "body": "/trunk merge --direct",
            "createdAt": "2026-01-01T00:00:00Z",
        }
        self.info["comments"] = [older_comment]
        lagged_url = f"https://github.com/{REPO}/pull/12#issuecomment-51"

        def lagged_run(args: list[str], cwd: str) -> tuple[int, str]:
            self.calls.append(args)
            return 0, lagged_url + "\n"

        res_lag = mergequeue.land(REPO, 12, head_4, str(DATA), run=lagged_run, view=self.view, mode="trunk-direct")
        self.assertTrue(res_lag["ok"] and res_lag["queued"] and not res_lag.get("already"))
        saved = json.loads(mergequeue._receipts_file().read_text(encoding="utf-8"))
        self.assertEqual(saved[f"{REPO}#12"]["commentUrl"], lagged_url)
        # Once GitHub exposes comment #51, it deduplicates; deleting #51 while #50 remains invalidates it.
        self.info["comments"].append({"id": "IC_51", "url": lagged_url, "body": "/trunk merge --direct"})
        self.assertTrue(self.land("trunk-direct", sha=head_4)["already"])
        self.info["comments"] = [older_comment]
        requeue_url_deleted = self.land("trunk-direct", sha=head_4)
        self.assertTrue(requeue_url_deleted["ok"] and requeue_url_deleted["queued"] and not requeue_url_deleted.get("already"))

        # 8. Active trunk-merge statusCheckRollup on headRefOid deduplicates even without a local receipt.
        mergequeue._receipts_file().unlink(missing_ok=True)
        self.info["comments"] = []
        self.info["statusCheckRollup"].append({"name": "trunk-merge", "status": "IN_PROGRESS"})
        calls_before = len(self.calls)
        self.assertTrue(self.land("trunk-direct", sha=head_4)["already"])
        self.assertEqual(len(self.calls), calls_before)

    def test_already_queued_trunk_variants(self) -> None:
        # Un-SHA-bound bare comments and unauthenticated SHA markers in comment body are rejected.
        self.assertFalse(mergequeue.already_queued_trunk([{"body": "/trunk merge"}], HEAD))
        self.assertFalse(mergequeue.already_queued_trunk([{"body": "/trunk merge --direct"}], HEAD))
        self.assertFalse(mergequeue.already_queued_trunk([{"body": "Queueing now\n  /trunk merge   --direct  "}], HEAD))
        self.assertFalse(mergequeue.already_queued_trunk([{"body": f"/trunk merge --direct\n<!-- board-trunk-sha: {HEAD} -->"}], HEAD))
        self.assertFalse(mergequeue.already_queued_trunk([{"body": f"/trunk merge\nboard-trunk-sha: {HEAD}"}], HEAD))
        # Authenticated structured SHA receipts deduplicate (case-insensitive) for both /trunk merge and /trunk merge --direct.
        self.assertTrue(mergequeue.already_queued_trunk([{"body": "/trunk merge", "headRefOid": HEAD}], HEAD))
        self.assertTrue(mergequeue.already_queued_trunk([{"body": "/trunk merge --direct", "head_sha": HEAD.upper()}], HEAD))
        self.assertTrue(mergequeue.already_queued_trunk([{"body": "Queueing now\n  /trunk merge   --direct  ", "commit_id": HEAD}], HEAD))
        # Invalid or non-40-hex SHAs fail closed.
        self.assertFalse(mergequeue.already_queued_trunk([{"body": "/trunk merge --direct", "headRefOid": "short"}], "short"))
        # Different head SHA does not deduplicate.
        self.assertFalse(mergequeue.already_queued_trunk([{"body": "/trunk merge --direct", "headRefOid": "d" * 40}], HEAD))
        # Prose mentioning the command inline does not falsely count as queued even with matching SHA.
        self.assertFalse(mergequeue.already_queued_trunk([{"body": "Please do not run /trunk merge --direct yet", "headRefOid": HEAD}], HEAD))
        # Active trunk-merge check context for the current head deduplicates; mismatched SHA does not.
        self.assertTrue(mergequeue.already_queued_trunk([{"name": "trunk-merge", "status": "PENDING"}], HEAD))
        self.assertFalse(mergequeue.already_queued_trunk([{"name": "trunk-merge", "status": "PENDING", "head_sha": "d" * 40}], HEAD))

    def test_running_trunk_and_github(self) -> None:
        self.info["statusCheckRollup"].append({"name": "trunk-merge", "status": "IN_PROGRESS"})
        self.assertTrue(self.land("auto")["already"])
        self.assertEqual(self.land("github"), dict(ok=True, queued=True, queue="github", commit="", reason=""))
        self.assertEqual(self.calls, [["pr", "merge", "12", "-R", REPO, "--auto", "--squash", "--match-head-commit", HEAD]])

    def test_failed_queue_does_not_admin_merge(self) -> None:
        def fail(args: list[str], cwd: str) -> tuple[int, str]:
            self.calls.append(args)
            return 1, "queue unavailable"
        for mode, expected_body in (("trunk", "/trunk merge"), ("trunk-direct", "/trunk merge --direct")):
            self.calls.clear()
            res = mergequeue.land(REPO, 12, HEAD, "", run=fail, view=self.view, mode=mode)
            self.assertFalse(res["ok"] or res["queued"])
            self.assertIn("queue unavailable", res["reason"])
            self.assertEqual(self.calls, [["pr", "comment", "12", "-R", REPO, "--body", expected_body]])
            self.assertFalse(mergequeue._receipts_file().exists())

    def test_local_comment(self) -> None:
        self.enterContext(patch.object(policy, "repo_identity", return_value=REPO))
        self.enterContext(patch.object(policy, "gh_target_is_identity", return_value=True))
        self.enterContext(patch.object(policy, "_gh_json", self.view))
        self.enterContext(patch.object(policy, "_merge_main_ci", return_value={"state": "green"}))
        def verdict_cmd(cmd: str) -> str:
            return policy.command_verdict(cmd, str(DATA), trunk_owner=lambda repo, branch: repo == REPO and branch == "feat/mine").action
        def verdict(body: str) -> str:
            return verdict_cmd(f'gh pr comment 12 --body "{body}"')
        trunk_variants = (
            "/trunk merge",
            "/trunk merge --direct",
            "  /trunk   merge   --direct  ",
            "/trunk\tmerge\t--direct",
            "LGTM\n/trunk merge",
            "Ready\r\n  /TRUNK   MERGE   --direct\r\nThanks",
            "/trunk merge --priority high",
        )
        for body in trunk_variants:
            self.assertIn(verdict(body), ("none", "allow"), body)
        self.assertIn(verdict_cmd('gh pr comment 12 --body "hi" --body "/trunk merge --direct"'), ("none", "allow"))

        self.info["statusCheckRollup"][0]["conclusion"] = "FAILURE"
        for body in trunk_variants:
            self.assertEqual(verdict(body), "refuse", body)
        self.assertEqual(verdict_cmd('gh pr comment 12 --body "hi" --body "/trunk merge --direct"'), "refuse")
        self.assertEqual(verdict_cmd('gh pr comment 12 --body="/trunk merge --direct"'), "refuse")
        self.assertEqual(verdict_cmd('gh pr comment 12 --edit-last --body "/trunk merge"'), "refuse")
        self.assertIn(verdict("ordinary comment"), ("none", "allow"))
        self.assertIn(verdict("Please do not run /trunk merge --direct yet"), ("none", "allow"))
        self.assertIn(verdict("/trunk cancel"), ("none", "allow"))

    def test_cloud_outcomes(self) -> None:
        self.enterContext(patch.dict(store.state["threads"], T1={"cloud": True, "cwd": str(DATA)}))
        self.enterContext(patch.object(policy, "repo_identity", return_value=REPO))
        self.enterContext(patch.object(policy, "load", return_value={"repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}))
        self.enterContext(patch.object(ownbranches, "of", return_value={"feat/mine"}))
        self.enterContext(patch.object(policy, "_gh_json", self.view))
        self.enterContext(patch.object(policy, "_merge_main_ci", return_value={"state": "green"}))
        self.enterContext(patch.object(cloudmerge, "RUN", self.gh_run))
        self.enterContext(patch.object(cloudmerge, "VIEW", self.view))
        log = self.enterContext(patch.object(store, "log_decision"))
        for mode, label in (
            ("direct", "merge commit"),
            ("trunk", "Trunk Merge Queue"),
            ("trunk-direct", "Trunk Merge Queue"),
            ("github", "GitHub Merge Queue"),
        ):
            self.info["comments"].clear()
            os.environ["BOARD_MERGE_QUEUE"] = mode
            store.state["threads"]["T1"]["reviewOk"] = {"quality": {"verdict": "approve",
                "src": [{"kind": "pr", "repo": REPO, "pr": 12, "head": HEAD}]}}
            res = cloudmerge.request("T1", REPO, 12, HEAD)
            reply = cloudmerge.reply_text(REPO, 12, HEAD, res)
            self.assertIn(label, reply)
            self.assertIn("#12", reply)
            self.assertIn("main's run", reply)
            entry = log.call_args.args[0]
            self.assertEqual(entry["decision"], "cloud-merge" if mode == "direct" else "cloud-merge-queued")
            self.assertEqual(entry["queue"], mode)
        self.assertIn(["pr", "comment", "12", "-R", REPO, "--body", "/trunk merge --direct"], self.calls)
        os.environ["BOARD_MERGE_QUEUE"] = "trunk-direct"
        self.info["statusCheckRollup"].append({"context": "trunk-merge", "state": "PENDING"})
        res_pending = cloudmerge.request("T1", REPO, 12, HEAD)
        self.assertTrue(res_pending["ok"] and res_pending["already"])
        self.assertIn("Trunk Merge Queue", cloudmerge.reply_text(REPO, 12, HEAD, res_pending))
        os.environ["BOARD_MERGE_QUEUE"] = "auto"
        self.assertTrue(cloudmerge.request("T1", REPO, 12, HEAD)["already"])
        self.info["statusCheckRollup"][0]["conclusion"] = "FAILURE"
        self.assertFalse(cloudmerge.request("T1", REPO, 12, HEAD)["ok"])
        self.assertEqual(len(self.calls), 4)

    def test_cloud_trunk_direct_end_to_end_over_http(self) -> None:
        """Real git repo, settings/policy files on disk, and loopback HTTP transport for trunk-direct."""
        import http.server
        import subprocess
        import threading
        import urllib.request

        repo_dir = DATA / "http-repo"
        shutil.rmtree(repo_dir, ignore_errors=True)
        repo_dir.mkdir(exist_ok=True)
        subprocess.run(["git", *config.GIT_SAFE, "init", str(repo_dir)], check=True, capture_output=True)
        subprocess.run(["git", *config.GIT_SAFE, "-C", str(repo_dir), "remote", "add", "origin", f"https://github.com/{REPO}.git"],
                       check=True, capture_output=True)
        policy_file = DATA / "http-policy.json"
        policy_file.write_text(json.dumps({"repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}), encoding="utf-8")
        self.settings.write_text(
            json.dumps({
                "merge_queue": {
                    "default": "direct",
                    "repos": {REPO: "trunk"},
                    "trunk_direct": {"default": False, "repos": {REPO: True}},
                }
            }),
            encoding="utf-8",
        )
        self.enterContext(patch.dict(os.environ, BOARD_POLICY=""))
        self.enterContext(patch.object(policy, "POLICY_FILE", policy_file))
        self.enterContext(patch.object(policy, "FORCED", None))
        self.enterContext(patch.object(policy, "_cache", {}))
        self.enterContext(patch.object(policy, "PR_STATE", None))
        self.enterContext(patch.object(policy, "PR_GREEN", None))
        self.enterContext(patch.object(policy, "_merge_main_ci", return_value={"state": "green"}))
        self.enterContext(patch.dict(store.state["threads"], T680={"cloud": True, "cwd": str(repo_dir)}))
        self.enterContext(patch.object(ownbranches, "of", return_value={"feat/mine"}))

        pr_state: dict[str, Any] = {
            **self.info,
            "comments": [],
            "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}],
        }
        received: list[list[str]] = []

        class GitHub(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append(args)
                result: dict[str, Any]
                if args[:2] == ["pr", "comment"]:
                    pr_state["comments"].append({
                        "id": f"IC_{len(pr_state['comments']) + 1}",
                        "author": {"login": "owner"},
                        "body": args[-1],
                        "createdAt": "2026-01-03T00:00:00Z",
                    })
                    result = {}
                elif args[0] == "pr":
                    result = pr_state
                elif "/compare/" in args[1]:
                    result = {"behind_by": 0}
                else:
                    result = {"default_branch": "main"}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

            def log_message(self, *_args: Any) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()

        def transport(args: list[str], cwd: str) -> dict[str, Any]:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}", data=json.dumps(args).encode(), method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 -- fixed loopback HTTP test server
                return json.load(resp)

        def run_transport(args: list[str], cwd: str) -> tuple[int, str]:
            return 0, json.dumps(transport(args, cwd))

        self.enterContext(patch.object(cloudmerge, "VIEW", transport))
        self.enterContext(patch.object(policy, "_gh_json", transport))
        self.enterContext(patch.object(cloudmerge, "RUN", run_transport))
        try:
            store.state["threads"]["T680"]["reviewOk"] = {"quality": {"verdict": "approve",
                "src": [{"kind": "pr", "repo": REPO, "pr": 12, "head": HEAD}]}}
            first = cloudmerge.request("T680", REPO, 12, HEAD)
            self.assertTrue(first["ok"] and first["queued"], first)
            self.assertEqual(first["queue"], "trunk-direct")
            self.assertEqual([c["body"] for c in pr_state["comments"]], ["/trunk merge --direct"])
            self.assertIn("Trunk Merge Queue", cloudmerge.reply_text(REPO, 12, HEAD, first))
            # Repeat for same head deduplicates via durable SHA receipt on disk.
            second = cloudmerge.request("T680", REPO, 12, HEAD)
            self.assertTrue(second["ok"] and second["already"], second)
            self.assertEqual(len([a for a in received if a[:2] == ["pr", "comment"]]), 1)
            # Force-push to a new head queues again even while the earlier comment remains on GitHub.
            new_head = "f" * 40
            pr_state["headRefOid"] = new_head
            store.state["threads"]["T680"]["reviewOk"] = {"quality": {"verdict": "approve",
                "src": [{"kind": "pr", "repo": REPO, "pr": 12, "head": new_head}]}}
            third = cloudmerge.request("T680", REPO, 12, new_head)
            self.assertTrue(third["ok"] and third["queued"] and not third.get("already"), third)
            self.assertEqual(len([a for a in received if a[:2] == ["pr", "comment"]]), 2)
        finally:
            server.shutdown()
            worker.join()
            server.server_close()

    def test_ejection_invalidates_receipt_and_allows_requeue(self) -> None:
        first = self.land("trunk-direct", sha=HEAD)
        self.assertTrue(first["ok"] and first["queued"] and not first.get("already"))
        self.assertTrue(self.land("trunk-direct", sha=HEAD)["already"])
        # Trunk ejects the PR after the receipt comment -> receipt no longer suppresses re-queueing.
        self.info["comments"].append({
            "id": "IC_eject",
            "author": {"login": "trunk-io"},
            "body": "❌ This pull request was removed from the merge queue because it failed tests.",
        })
        second = self.land("trunk-direct", sha=HEAD)
        self.assertTrue(second["ok"] and second["queued"] and not second.get("already"))
        self.assertEqual(len(self.calls), 2)

    def test_pr_sweep_queue_uses_extended_gh_memo_budget(self) -> None:
        import time as _time
        from board import ghcalls, pr_sweep, reviewgate
        observed = []
        pr = {
            "number": 12, "state": "OPEN", "headRefOid": HEAD, "headRefName": "feat/mine",
            "baseRefName": "main", "isCrossRepository": False, "isDraft": False,
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "",
            "autoMergeRequest": None, "comments": [],
            "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}],
        }

        def fake_json(caller, args, **kw):
            memo = policy._GH_MEMO.get()
            if args[:2] == ["pr", "view"] and "-R" in args:
                observed.append((memo is not None, (memo["deadline"] - _time.monotonic()) if memo else 0.0))
                return None
            return pr

        with (
            patch.object(reviewgate, "setting_on", return_value=False),
            patch.object(ghcalls, "json_call", side_effect=fake_json),
        ):
            self.assertFalse(pr_sweep.queue(REPO, str(DATA), pr, ""))
        self.assertTrue(observed and observed[0][0])
        self.assertGreater(observed[0][1], 20.0)

    def test_trunk_check_name_variants_and_active_statuses(self) -> None:
        # Live GitHub Trunk checks use "Trunk Merge Queue (main)" and app.trunk.io URLs;
        # commit statuses may also be lowercase or WAITING/REQUESTED.
        variants = [
            {"name": "Trunk Merge Queue (main)", "status": "IN_PROGRESS"},
            {"name": "Merge Queue", "detailsUrl": "https://app.trunk.io/osnova/merge-queue/id/842", "status": "WAITING"},
            {"context": "trunk-merge", "state": "pending"},
            {"name": "Trunk Merge Queue (main)", "status": "REQUESTED"},
        ]
        for check in variants:
            with self.subTest(check=check):
                pr_info = {"headRefOid": HEAD, "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}, check]}
                self.assertTrue(mergequeue.already_queued_trunk([check], HEAD))
                self.assertTrue(mergequeue.trunk_running(pr_info, HEAD))
                self.assertEqual(mergequeue.mode_for(REPO, {"merge_queue": "auto"}, pr_info=pr_info), "trunk")

        # mergequeue.land() sees an active "Trunk Merge Queue (main)" check as already queued (zero duplicate comments).
        self.info["statusCheckRollup"].append({"name": "Trunk Merge Queue (main)", "status": "IN_PROGRESS"})
        res = self.land("trunk-direct", sha=HEAD)
        self.assertTrue(res["ok"] and res["queued"] and res.get("already"), res)
        self.assertEqual(self.calls, [])

        # cloudmerge.landing_gate() accepts a pending Trunk Merge Queue check on a green PR.
        info = {
            "state": "OPEN",
            "headRefOid": HEAD,
            "headRefName": "feat/mine",
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "BLOCKED",
            "statusCheckRollup": [
                {"name": "lint", "conclusion": "SUCCESS"},
                {"name": "Trunk Merge Queue (main)", "status": "IN_PROGRESS"},
            ],
        }
        pr_out: dict[str, Any] = {}

        def view_stub(args: list[str], _cwd: str) -> dict[str, Any]:
            if args[:1] == ["api"] and "/branches/" in args[1]:
                return {"protected": True}
            if args[:1] == ["api"] and "/compare/" in args[1]:
                return {"behind_by": 0}
            if args[:1] == ["api"] and "/commits/main/check-runs" in args[1]:
                return {"total_count": 1, "check_runs": [{"name": "lint", "head_sha": HEAD, "conclusion": "success"}]}
            return info

        with (
            patch.object(cloudmerge, "VIEW", view_stub),
            patch.object(policy, "_gh_json", view_stub),
            patch.object(policy, "_merge_main_ci", return_value={"state": "green", "failing_jobs": [], "head_sha": HEAD}),
        ):
            why, mode = cloudmerge.landing_gate(
                REPO, 12, HEAD, str(DATA), "main", [{"repo": REPO, "allow": ["admin-merge"]}], info, "trunk-direct", pr_out
            )
        self.assertEqual((why, mode), ("", "trunk-direct"))

    def test_cloudmerge_parse_markdown_variants(self) -> None:
        answer = "\n".join([
            f"**MERGE REQUEST:** {REPO}#850 {HEAD}",
            f"- **MERGE REQUEST**: [{REPO}#851](https://github.com/{REPO}/pull/851) `{HEAD}`",
            f"> `MERGE REQUEST:` `{REPO}#852` `{HEAD}`",
            f"MERGE REQUEST: [{REPO}#853](https://github.com/{REPO}/pull/853\nextra) {HEAD}",
        ])
        parsed = cloudmerge.parse(answer)
        self.assertEqual(parsed, [(REPO, 850, HEAD), (REPO, 851, HEAD), (REPO, 852, HEAD)])

    def test_cloudmerge_request_reuses_pr_data_without_duplicate_pr_view(self) -> None:
        import subprocess
        repo_dir = DATA / "reused-pr-data-repo"
        subprocess.run(["git", *config.GIT_SAFE, "init", str(repo_dir)], check=True, capture_output=True)
        subprocess.run(["git", *config.GIT_SAFE, "-C", str(repo_dir), "remote", "add", "origin", f"https://github.com/{REPO}.git"],
                       check=True, capture_output=True)
        ownbranches.record("T680", "git checkout -b feat/mine")
        self.settings.write_text(json.dumps({"merge_queue": {"repos": {REPO: "trunk-direct"}}}))
        policy_file = DATA / "reuse-policy.json"
        policy_file.write_text(json.dumps({"repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, BOARD_POLICY=""))
        self.enterContext(patch.object(policy, "POLICY_FILE", policy_file))
        self.enterContext(patch.object(policy, "FORCED", None))
        self.enterContext(patch.object(policy, "_cache", {}))
        self.enterContext(patch.object(policy, "PR_STATE", None))
        self.enterContext(patch.object(policy, "PR_GREEN", None))
        self.enterContext(patch.object(policy, "_merge_main_ci", return_value={"state": "green", "failing_jobs": [], "head_sha": HEAD}))

        store.state["threads"]["T680"] = {
            "id": "T680",
            "cloud": True,
            "cwd": str(repo_dir),
            "created": "2026-01-01T00:00:00Z",
        }
        pr_state = {
            "state": "OPEN",
            "headRefName": "feat/mine",
            "headRefOid": HEAD,
            "isCrossRepository": False,
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "BLOCKED",
            "createdAt": "2026-01-02T00:00:00Z",
            "author": {"login": "owner"},
            "commits": [{"oid": HEAD, "committedDate": "2026-01-02T00:00:00Z"}],
            "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}],
            "comments": [],
        }
        pr_view_calls: list[list[str]] = []

        def fake_view(args: list[str], _cwd: str) -> dict[str, Any]:
            if args[:2] == ["pr", "view"]:
                pr_view_calls.append(args)
                return dict(pr_state)
            if args[:1] == ["api"] and "/branches/" in args[1]:
                return {"protected": True}
            if args[:1] == ["api"] and "/compare/" in args[1]:
                return {"behind_by": 0}
            return {"default_branch": "main"}

        def fake_run(args: list[str], _cwd: str) -> tuple[int, str]:
            pr_state["comments"].append({"id": "IC_reused", "body": args[-1]})
            return 0, json.dumps({"id": "IC_reused", "url": f"https://github.com/{REPO}/pull/12#issuecomment-1"})

        with (
            patch.object(cloudmerge, "VIEW", fake_view),
            patch.object(policy, "_gh_json", fake_view),
            patch.object(cloudmerge, "RUN", fake_run),
        ):
            store.state["threads"]["T680"]["reviewOk"] = {"quality": {"verdict": "approve",
                "src": [{"kind": "pr", "repo": REPO, "pr": 12, "head": HEAD}]}}
            res = cloudmerge.request("T680", REPO, 12, HEAD)
            self.assertTrue(res["ok"] and res["queued"], res)
            # refusal() fetches pr view once (with mergeable,mergeStateStatus) and passes pr_data to policy.pr_check(),
            # so landing_gate() does NOT issue a second pr view call. Only land() fetches comments before commenting.
            refusal_views = [a for a in pr_view_calls if "isCrossRepository" in a[-1]]
            check_views = [a for a in pr_view_calls if a[-1] == "statusCheckRollup,state,headRefOid,mergeStateStatus,mergeable,baseRefName"]
            self.assertEqual(len(refusal_views), 1, pr_view_calls)
            self.assertEqual(check_views, [], pr_view_calls)

            # Direct call to policy.pr_check(..., pr_data=...) outside gh_memo() also forwards pr_data without calling pr view.
            before = len(pr_view_calls)
            state, base = policy.pr_check("12", REPO, str(repo_dir), HEAD, pr_data=pr_state)
            self.assertEqual((state, base), ("green", "main"))
            self.assertEqual(len(pr_view_calls), before)

    def test_cloudobserve_apply_history_isolates_unrelated_finished_message_conflict(self) -> None:
        from board import cloudobserve, cloudturns
        now_iso = store.now()
        other_t = {"id": "T_OTHER", "run": "idle", "status": "need"}
        other_msg = {"id": "m_other", "thread": "T_OTHER", "state": "answered", "answeredAt": now_iso, "answer": "Original answer"}
        target_t = {"id": "T_OBS", "runId": "r_obs", "cloud": True, "cloudProvider": "codex", "run": "idle", "status": "need", "cutOff": "m_obs"}
        target_msg = {"id": "m_obs", "thread": "T_OBS", "state": "stopped", "answeredAt": now_iso, "answer": store.CUT_OFF_ANSWER}
        store.state.update(threads={"T_OTHER": other_t, "T_OBS": target_t}, messages=[other_msg, target_msg])
        store.flush()
        # Mutate the unrelated finished message in memory so a non-isolated flush would raise FinishedMessageConflict.
        other_msg["answer"] = "Corrupted mutation"

        guard = cloudturns.guard("T_OBS")
        cloudturns.claim({"thread": "T_OBS", "message": "m_obs", "run": "r_obs", "session": "s_obs", "request_guard": str(guard)})
        cloudturns.receipt(guard, watcher_pid=1073741831, turn="turn_1")
        record = cloudturns.get_guard("T_OBS")
        info = cloudturns.request_info("T_OBS")
        final_answer = f"Done.\nMERGE REQUEST: {REPO}#12 {HEAD}"
        history = {
            "session": "s_obs",
            "history": [{
                "turn": {"id": "turn_1", "status": "completed"},
                "items": [{
                    "turnId": "turn_1",
                    "item": {"type": "agentMessage", "phase": "final_answer", "text": final_answer},
                }],
            }],
        }
        handled: list[tuple[str, str]] = []
        with (
            patch.object(store, "background", True),
            patch.object(cloudmerge, "handle", side_effect=lambda tid, msg: handled.append((tid, msg["answer"]))),
        ):
            cloudobserve._apply_history("T_OBS", info, record, history)
        self.assertFalse(cloudturns.has_guard("T_OBS"))
        self.assertEqual(handled, [("T_OBS", final_answer)])
        persisted = store.load()
        obs_msgs = [m for m in persisted["messages"] if m.get("thread") == "T_OBS"]
        other_msgs = [m for m in persisted["messages"] if m.get("thread") == "T_OTHER"]
        self.assertTrue(any(m.get("state") == "answered" and m.get("answer") == final_answer for m in obs_msgs), obs_msgs)
        self.assertEqual([m.get("answer") for m in other_msgs], ["Original answer"])

