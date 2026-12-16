"""Wave 6B queue configuration, GitHub interactions and policy."""
import fnmatch
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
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
                          ref_branch: str = "", ui_changed: bool = False) -> dict:
    """Evaluate checks.yml trigger matching, concurrency cancellation, and job/status names."""
    triggers = workflow_doc.get("on") if "on" in workflow_doc else workflow_doc[True]
    triggered = False
    if event_name == "push":
        branches = (triggers.get("push") or {}).get("branches") or []
        triggered = any(fnmatch.fnmatch(ref_branch, pat) for pat in branches)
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
    def setUp(self):
        self.enterContext(patch.dict(os.environ, BOARD_MERGE_QUEUE="", BOARD_TRUNK_DIRECT="", GH_REPO="", GH_HOST=""))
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
        workflow_path = ROOT / ".github/workflows/checks.yml"
        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertFalse((ROOT / "scripts" / "check_merge_losses.py").exists())
        self.assertNotIn("  merge-losses:", workflow)

        doc = yaml.safe_load(workflow)
        self.assertIsInstance(doc, dict)
        triggers = doc.get("on") if "on" in doc else doc[True]
        push_branches = (triggers.get("push") or {}).get("branches") or []
        self.assertEqual(push_branches, ["main"])
        self.assertIn("pull_request", triggers)
        self.assertIn("merge_group", triggers)

        shard_job = doc["jobs"]["tests-ubuntu-shard"]
        self.assertEqual(shard_job["runs-on"], "ubuntu-latest")
        self.assertNotIn("needs", shard_job)
        self.assertEqual(shard_job["strategy"]["matrix"]["shard"], [1, 2])
        self.assertFalse(shard_job["strategy"]["fail-fast"])
        shard_cmd = "\n".join(str(step.get("run", "")) for step in shard_job["steps"])
        self.assertIn("scripts/test_shard.py", shard_cmd)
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

        # Trunk/main/merge_group keep the named `tests (windows-latest)` blocking status via a fast
        # Windows-critical smoke suite (~1m), while full Windows coverage runs in nightly-windows.yml.
        self.assertNotIn("tests-windows-shard", doc["jobs"])
        win_smoke_job = doc["jobs"]["tests-windows"]
        self.assertEqual(win_smoke_job.get("name"), "tests (windows-latest)")
        self.assertEqual(win_smoke_job["runs-on"], "windows-latest")
        self.assertNotIn("needs", win_smoke_job)
        win_smoke_cmd = "\n".join(str(step.get("run", "")) for step in win_smoke_job["steps"])
        self.assertIn("scripts/test_shard.py", win_smoke_cmd)
        self.assertIn("--windows-smoke", win_smoke_cmd)
        self.assertIn("--run", win_smoke_cmd)
        self.assertIn("pytest-xdist", win_smoke_cmd)
        self.assertIn("-n auto", win_smoke_cmd)
        self.assertIn("--dist loadfile", win_smoke_cmd)
        self.assertIn("--no-loadscope-reorder", win_smoke_cmd)

        # Real shard script partitions every non-browser test file disjointly in LPT order and lists valid smoke files.
        import subprocess
        expected_files = sorted(
            p.relative_to(ROOT).as_posix()
            for p in (ROOT / "tests").rglob("*.py")
            if not any(part in {"browser", "fixtures", "__pycache__"} for part in p.relative_to(ROOT / "tests").parts[:-1])
            and (p.name.startswith("test_") or p.name.endswith("_test.py"))
        )
        for total, expected_heads in (
            (2, ["tests/test_policy_hook.py", "tests/test_restart_keeps_timers.py"]),
            (4, ["tests/test_policy_hook.py", "tests/test_restart_keeps_timers.py",
                 "tests/test_followups_http.py", "tests/test_status_and_routing.py"]),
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
            ["--shard", "3", "--total", "2"],
            ["--windows-smoke", "--shard", "1", "--total", "2"],
        ):
            bad = subprocess.run(
                [sys.executable, "-I", str(ROOT / "scripts/test_shard.py"), *bad_args],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertNotEqual(bad.returncode, 0)

        trunk_cfg = yaml.safe_load((ROOT / ".trunk/trunk.yaml").read_text(encoding="utf-8"))
        required_statuses = trunk_cfg["merge"]["required_statuses"]
        self.assertEqual(required_statuses, ["lint", "ui-gate", "tests (ubuntu-latest)", "tests (windows-latest)"])

        # Trunk creates temporary draft PRs on trunk-merge/pr-*; push must NOT trigger a duplicate run.
        trunk_branch = "trunk-merge/pr-580/11111111-2222-3333-4444-555555555555"
        push_trunk = _eval_checks_workflow(doc, event_name="push", ref_branch=trunk_branch)
        self.assertFalse(push_trunk["triggered"])

        # Trunk temporary PR triggers ONCE via pull_request and reports all 4 required statuses even without UI edits.
        pr_trunk = _eval_checks_workflow(doc, event_name="pull_request", head_ref=trunk_branch, ui_changed=False)
        self.assertTrue(pr_trunk["triggered"])
        self.assertFalse(pr_trunk["cancel_in_progress"])
        self.assertEqual(set(pr_trunk["statuses"]), set(required_statuses))

        # Regular PR keeps Linux-only parallel tests + UI path filtering and cancels superseded runs.
        pr_docs = _eval_checks_workflow(doc, event_name="pull_request", head_ref="feat/docs-only", ui_changed=False)
        self.assertTrue(pr_docs["triggered"])
        self.assertTrue(pr_docs["cancel_in_progress"])
        self.assertEqual(pr_docs["statuses"], ["lint", "tests (ubuntu-latest)"])

        pr_ui = _eval_checks_workflow(doc, event_name="pull_request", head_ref="feat/ui", ui_changed=True)
        self.assertEqual(pr_ui["statuses"], ["lint", "ui-gate", "tests (ubuntu-latest)"])

        # Push to main, merge_group, and workflow_dispatch run all 4 required statuses without cancelling in progress.
        for ev, kwargs in (("push", {"ref_branch": "main"}), ("merge_group", {}), ("workflow_dispatch", {})):
            res = _eval_checks_workflow(doc, event_name=ev, **kwargs)
            self.assertTrue(res["triggered"])
            self.assertFalse(res["cancel_in_progress"])
            self.assertEqual(set(res["statuses"]), set(required_statuses))

        # lint path detection is skipped on trunk-merge/** so ui-gate never depends on changed paths there.
        paths_step = next(step for step in doc["jobs"]["lint"]["steps"] if step.get("id") == "paths")
        self.assertEqual(paths_step["if"], "github.event_name == 'pull_request' && !startsWith(github.head_ref, 'trunk-merge/')")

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
        self.assertIn("pytest-xdist", win_cmd)
        self.assertIn("-n auto", win_cmd)
        self.assertIn("--dist loadfile", win_cmd)
        self.assertIn("--no-loadscope-reorder", win_cmd)
        self.assertIn("--ignore=tests/browser", win_cmd)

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

    def test_trunk_direct_configuration(self):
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

    def test_invalid_trunk_direct_values_fail_closed(self):
        invalid_values = ("disabled", "never", "nope", "fals", "2", 1, 2, ["false"], {"enabled": True})
        for bad in invalid_values:
            with self.subTest(bad=bad):
                cfg_mq = {"merge_queue": {"default": "trunk", "trunk_direct": bad}}
                self.assertEqual(mergequeue.mode_for(REPO, cfg_mq), "trunk")
                self.assertFalse(mergequeue.trunk_direct_for(REPO, cfg_mq))

                cfg_top = {"merge_queue": "trunk", "trunk_direct": bad}
                self.assertEqual(mergequeue.mode_for(REPO, cfg_top), "trunk")
                self.assertFalse(mergequeue.trunk_direct_for(REPO, cfg_top))

                # Invalid per-repo entry must fail closed even when default is True.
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

        # Invalid non-empty BOARD_TRUNK_DIRECT env value must fail closed even over trunk-direct settings.
        for bad_env in ("disabled", "never", "maybe", "2"):
            with self.subTest(bad_env=bad_env):
                with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk-direct", BOARD_TRUNK_DIRECT=bad_env):
                    self.assertEqual(mergequeue.mode_for(REPO), "trunk")
                    self.assertFalse(mergequeue.trunk_direct_for(REPO))
                with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk", BOARD_TRUNK_DIRECT=bad_env):
                    self.assertEqual(mergequeue.mode_for(REPO, {"merge_queue": {"default": "trunk", "trunk_direct": True}}), "trunk")

    def test_trunk_once_per_head(self):
        self.info["comments"].append({"body": "/trunk merge", "createdAt": "2026-01-01T00:00:00Z"})
        self.assertEqual(self.land("trunk"), dict(ok=True, queued=True, queue="trunk", commit="", reason=""))
        self.assertTrue(self.land("trunk")["already"])
        self.assertEqual(self.calls, [["pr", "comment", "12", "-R", REPO, "--body", "/trunk merge"]])
        self.info["headRefOid"] = "c" * 40
        self.assertFalse(self.land("trunk")["ok"])
        self.assertEqual(len(self.calls), 1)

    def test_trunk_direct_invocation_and_dedup(self):
        # Old comment before commit date does not block queueing the new head.
        self.info["comments"].append({"body": "/trunk merge --direct", "createdAt": "2026-01-01T00:00:00Z"})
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
        # Re-landing in either trunk-direct or trunk mode recognizes /trunk merge --direct as already queued.
        self.assertTrue(self.land()["already"])
        self.assertTrue(self.land("trunk")["already"])
        self.assertEqual(len(self.calls), 1)

    def test_sha_deduplication_with_misleading_commit_timestamps(self):
        # 1. Positive timezone offset: 02:00+02:00 == 00:00Z; comment at 00:30Z IS after commit -> deduplicate.
        self.info["commits"] = [{"oid": HEAD, "committedDate": "2026-01-02T02:00:00+02:00"}]
        self.info["comments"] = [{"body": "/trunk merge --direct", "createdAt": "2026-01-02T00:30:00Z"}]
        self.assertTrue(self.land("trunk-direct")["already"])
        self.assertEqual(self.calls, [])

        # 2. Negative timezone offset: 00:00-08:00 == 08:00Z; comment at 05:00Z is BEFORE commit -> must queue.
        self.info["commits"] = [{"oid": HEAD, "committedDate": "2026-01-02T00:00:00-08:00"}]
        self.info["comments"] = [{"body": "/trunk merge --direct", "createdAt": "2026-01-02T05:00:00Z"}]
        res = self.land("trunk-direct")
        self.assertTrue(res["ok"] and res["queued"] and not res.get("already"))
        self.assertEqual(len(self.calls), 1)

        # 3. Clock-skewed future commit timestamp: explicit same-SHA comment still deduplicates.
        self.calls.clear()
        self.info["commits"] = [{"oid": HEAD, "committedDate": "2026-01-02T01:00:00Z"}]
        self.info["comments"] = [{"body": "/trunk merge --direct", "headRefOid": HEAD.upper(), "createdAt": "2026-01-02T00:05:00Z"}]
        self.assertTrue(self.land("trunk-direct")["already"])
        self.assertEqual(self.calls, [])

        # 4. Backdated commit with newer comment scoped to an OLD head SHA -> must NOT deduplicate.
        self.info["commits"] = [{"oid": HEAD, "committedDate": "2026-01-01T00:00:00Z"}]
        self.info["comments"] = [{"body": "/trunk merge --direct", "headRefOid": "d" * 40, "createdAt": "2026-01-05T00:00:00Z"}]
        res = self.land("trunk-direct")
        self.assertTrue(res["ok"] and res["queued"] and not res.get("already"))
        self.assertEqual(len(self.calls), 1)

        # 5. Cherry-picked/backdated head commit stacked after a newer PR commit -> old comment must NOT deduplicate.
        self.calls.clear()
        self.info["commits"] = [
            {"oid": "d" * 40, "committedDate": "2026-01-04T00:00:00Z"},
            {"oid": HEAD, "committedDate": "2026-01-01T00:00:00Z"},
        ]
        self.info["comments"] = [{"body": "/trunk merge", "createdAt": "2026-01-02T00:00:00Z"}]
        res = self.land("trunk-direct")
        self.assertTrue(res["ok"] and res["queued"] and not res.get("already"))
        self.assertEqual(len(self.calls), 1)

        # 6. Missing head committedDate: old un-SHA-scoped comment must NOT suppress queueing,
        #    but an explicit same-SHA comment still deduplicates.
        self.calls.clear()
        self.info["commits"] = [{"oid": HEAD}]
        self.info["comments"] = [{"body": "/trunk merge --direct", "createdAt": "2026-01-01T00:00:00Z"}]
        res = self.land("trunk-direct")
        self.assertTrue(res["ok"] and res["queued"] and not res.get("already"))
        self.assertEqual(len(self.calls), 1)

        self.calls.clear()
        self.info["comments"] = [{"body": "/trunk merge --direct", "head_sha": HEAD, "createdAt": "2026-01-01T00:00:00Z"}]
        self.assertTrue(self.land("trunk-direct")["already"])
        self.assertEqual(self.calls, [])

    def test_already_queued_trunk_variants(self):
        self.assertTrue(mergequeue.already_queued_trunk([{"body": "/trunk merge"}], HEAD))
        self.assertTrue(mergequeue.already_queued_trunk([{"body": "/trunk merge --direct"}], HEAD))
        self.assertTrue(mergequeue.already_queued_trunk([{"body": "Queueing now\n  /trunk merge   --direct  "}], HEAD))
        # Different head SHA does not deduplicate.
        self.assertFalse(mergequeue.already_queued_trunk([{"body": "/trunk merge --direct", "headRefOid": "d" * 40}], HEAD))
        # Same head SHA deduplicates (case-insensitive).
        self.assertTrue(mergequeue.already_queued_trunk([{"body": "/trunk merge --direct", "head_sha": HEAD.upper()}], HEAD))
        # Prose mentioning the command inline does not falsely count as queued.
        self.assertFalse(mergequeue.already_queued_trunk([{"body": "Please do not run /trunk merge --direct yet"}], HEAD))

    def test_running_trunk_and_github(self):
        self.info["statusCheckRollup"].append({"name": "trunk-merge", "status": "IN_PROGRESS"})
        self.assertTrue(self.land("auto")["already"])
        self.assertEqual(self.land("github"), dict(ok=True, queued=True, queue="github", commit="", reason=""))
        self.assertEqual(self.calls, [["pr", "merge", "12", "-R", REPO, "--auto", "--squash", "--match-head-commit", HEAD]])

    def test_failed_queue_does_not_admin_merge(self):
        def fail(args, cwd):
            self.calls.append(args)
            return 1, "queue unavailable"
        for mode, expected_body in (("trunk", "/trunk merge"), ("trunk-direct", "/trunk merge --direct")):
            self.calls.clear()
            res = mergequeue.land(REPO, 12, HEAD, "", run=fail, view=self.view, mode=mode)
            self.assertFalse(res["ok"] or res["queued"])
            self.assertIn("queue unavailable", res["reason"])
            self.assertEqual(self.calls, [["pr", "comment", "12", "-R", REPO, "--body", expected_body]])

    def test_local_comment(self):
        self.enterContext(patch.object(policy, "repo_identity", return_value=REPO))
        self.enterContext(patch.object(policy, "gh_target_is_identity", return_value=True))
        self.enterContext(patch.object(policy, "_gh_json", self.view))
        self.enterContext(patch.object(policy, "_merge_main_ci", return_value={"state": "green"}))
        def verdict_cmd(cmd):
            return policy.command_verdict(cmd, str(DATA), own_branches=["feat/mine"]).action
        def verdict(body):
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
        for mode, label in (
            ("direct", "merge commit"),
            ("trunk", "Trunk Merge Queue"),
            ("trunk-direct", "Trunk Merge Queue"),
            ("github", "GitHub Merge Queue"),
        ):
            self.info["comments"].clear()
            os.environ["BOARD_MERGE_QUEUE"] = mode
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

    def test_cloud_trunk_direct_end_to_end_over_http(self):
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

        pr_state = {
            **self.info,
            "comments": [],
            "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}],
        }
        received: list[list[str]] = []

        class GitHub(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append(args)
                if args[:2] == ["pr", "comment"]:
                    pr_state["comments"].append({"body": args[-1], "createdAt": "2026-01-03T00:00:00Z"})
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

            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()

        def transport(args, cwd):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}", data=json.dumps(args).encode(), method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 -- fixed loopback HTTP test server
                return json.load(resp)

        self.enterContext(patch.object(cloudmerge, "VIEW", transport))
        self.enterContext(patch.object(policy, "_gh_json", transport))
        self.enterContext(patch.object(cloudmerge, "RUN", lambda args, cwd: (0, json.dumps(transport(args, cwd)))))
        try:
            first = cloudmerge.request("T680", REPO, 12, HEAD)
            self.assertTrue(first["ok"] and first["queued"], first)
            self.assertEqual(first["queue"], "trunk-direct")
            self.assertEqual(pr_state["comments"], [{"body": "/trunk merge --direct", "createdAt": "2026-01-03T00:00:00Z"}])
            self.assertIn("Trunk Merge Queue", cloudmerge.reply_text(REPO, 12, HEAD, first))
            second = cloudmerge.request("T680", REPO, 12, HEAD)
            self.assertTrue(second["ok"] and second["already"], second)
            self.assertEqual(len([a for a in received if a[:2] == ["pr", "comment"]]), 1)
        finally:
            server.shutdown()
            worker.join()
            server.server_close()
