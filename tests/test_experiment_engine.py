"""Tests for Experiment Engine v1: specs, budgets, Turn-1 preflight abort gate, stamps, fleet mode and runner."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-exp-engine-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "no-settings.json")
os.environ["BOARD_DOTENV"] = "0"
sys.path.insert(0, str(ROOT))

from board import app, continuity, generations, reviews, store, usage
from board.experiments import (
    BudgetCaps,
    BudgetSnapshot,
    PreflightAbortController,
    Turn1Expectation,
    Turn1Receipt,
    check_budget,
    check_stop_rules,
    count_gh_calls,
    fleet as exp_fleet,
    load_spec,
    runner,
    validate_spec,
    verify_turn1_events,
    verify_worktree,
)


class ExperimentEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="exp-case-"))
        self.ledger = self.tmp / "experiments.jsonl"
        self.evidence = self.tmp / "evidence"

    def test_shipped_specs_validate(self) -> None:
        for exp_id in ("AA-001", "E-001", "E-002", "E-004"):
            spec = load_spec(ROOT / "docs" / "experiments" / exp_id / "spec.yaml")
            errs = validate_spec(spec)
            self.assertEqual(errs, [], f"{exp_id} validation failed: {errs}")

    def test_spec_validation_rejects_multi_factor_missing_caps_and_prod_names(self) -> None:
        bad_path = self.tmp / "bad.yaml"
        bad_path.write_text(
            "\n".join([
                "id: E-999",
                "title: Test against customer-prod",
                "hypothesis: Try changing two things at once on a repo",
                "factor: {setting: claude_routing}",
                "arms:",
                "  control: {claude_routing: false, effort: low}",
                "  variant: {claude_routing: true, effort: high}",
                "workload: {tasks: synthetic, rev: 1, task_count: 4, repeats: 1}",
                "primary: pass rate",
                "rule: adopt if better",
                "budget: {usd: 10, gh_calls: 0}",
            ]),
            encoding="utf-8",
        )
        spec = load_spec(bad_path)
        errs = validate_spec(spec, blocked_names=["customer-prod"])
        joined = " | ".join(errs)
        self.assertIn("differ outside factor", joined)
        self.assertIn("budget missing required caps", joined)
        self.assertIn("forbidden", joined)
        self.assertIn("case_study", joined)

    def test_generation_fingerprint_stamps_usage_decisions_and_dims(self) -> None:
        with mock.patch.dict(os.environ, {"BOARD_EXP_ID": "E-002", "BOARD_EXP_ARM": "sonnet"}, clear=False):
            fp = generations.fingerprint()
            self.assertIn("behaviour_hash", fp)
            self.assertIn("authority_hash", fp)
            self.assertIn("settings_hash", fp)
            self.assertIn("stats_hash", fp)
            self.assertIn("knobs", fp)
            self.assertEqual(fp.get("exp"), "E-002")
            self.assertEqual(fp.get("arm"), "sonnet")
            self.assertIn("gen", usage.DIMS)
            self.assertIn("exp", usage.DIMS)
            self.assertIn("arm", usage.DIMS)

            dec_log = self.tmp / "decisions.jsonl"
            with mock.patch.object(store, "DECISIONS_LOG", dec_log), mock.patch.object(store, "_ready"):
                store.log_decision({"thread": "T1", "decision": "note", "source": "rule", "reason": "test"})
            dec_row = json.loads(dec_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(dec_row["gen"], fp["gen"])
            self.assertEqual(dec_row["exp"], "E-002")
            self.assertEqual(dec_row["arm"], "sonnet")

            usage_log = self.tmp / "usage.jsonl"
            with mock.patch.object(usage, "LEDGER", usage_log):
                usage.record_start("T1", "r1", {"cwd": str(self.tmp), "engine": "fixture-agent"})
            u_row = json.loads(usage_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(u_row["gen"], fp["gen"])
            self.assertEqual(u_row["exp"], "E-002")
            self.assertEqual(u_row["arm"], "sonnet")

        # Portable comparison ignores exp/arm/board metadata, flags non-factor drift.
        fp_other = dict(fp, exp="E-002", arm="control", board="b2")
        self.assertEqual(generations.compare_parts(fp, fp_other), [])
        fp_drift = dict(fp, prompts_hash="deadbeef")
        self.assertEqual(generations.compare_parts(fp, fp_drift), ["prompts_hash"])

    def test_five_cap_budget_and_stop_rules(self) -> None:
        caps = BudgetCaps(usd=1.0, window_share=0.10, gh_calls=0, boards=2, hours=1.0, max_real_runs=6)
        self.assertIsNone(check_budget(caps, BudgetSnapshot(usd=0.5, window_share=0.05, gh_calls=0, boards=2, hours=0.2)))
        self.assertIn("usd", check_budget(caps, BudgetSnapshot(usd=1.0)) or "")
        self.assertIn("window_share", check_budget(caps, BudgetSnapshot(window_share=0.10)) or "")
        self.assertIn("gh_calls", check_budget(caps, BudgetSnapshot(gh_calls=1)) or "")
        self.assertIn("boards", check_budget(caps, BudgetSnapshot(boards=3)) or "")
        self.assertIn("hours", check_budget(caps, BudgetSnapshot(hours=1.0)) or "")
        verdict, reason = check_stop_rules(caps, BudgetSnapshot(lost_runs=3, total_runs=10)) or ("", "")
        self.assertEqual(verdict, "invalid")
        self.assertIn("20%", reason)

        gh_log = self.tmp / "fake_gh.log"
        gh_log.write_text('["pr","view"]\n["api","rate_limit"]\n', encoding="utf-8")
        self.assertEqual(count_gh_calls([gh_log]), 2)

    def test_turn1_unknown_skill_aborts_before_any_task_starts(self) -> None:
        spec = load_spec(ROOT / "docs" / "experiments" / "E-002" / "spec.yaml")
        started_tasks: list[str] = []

        def probe(arm: str, _cfg: dict, expect: Turn1Expectation) -> Turn1Receipt:
            events = [
                {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"},
                {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "core:start-agent"}},
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Unknown skill: core:start-agent"},
                {"type": "result"},
            ]
            return verify_turn1_events(events, expect)

        def executor(task: dict, _arm: str, _cfg: dict) -> dict:
            started_tasks.append(str(task["id"]))
            return {"passed": True, "cost_usd": 0.0}

        res = runner.run_paired_tasks(
            spec,
            [{"id": "t1"}, {"id": "t2"}],
            executor=executor,
            probe=probe,
            ledger_path=self.ledger,
            evidence_dir=self.evidence,
            expect_for_arm=lambda _a, _c: Turn1Expectation(expected_skill="core:start-agent"),
        )
        self.assertEqual(res.verdict, "invalid")
        self.assertEqual(started_tasks, [])
        self.assertTrue((self.evidence / "E-002-invalid-receipt.json").is_file())

    def test_turn1_strict_requires_matching_tool_result_model_and_compaction(self) -> None:
        # Invocation without matching tool_result MUST fail strict gate (fixes TurnOne.verified gap).
        incomplete = verify_turn1_events(
            [
                {"type": "system", "subtype": "init", "model": "claude-opus-5-5"},
                {"type": "tool_use", "id": "c1", "name": "Skill", "input": {"skill": "core:review-work"}},
                {"type": "result"},
            ],
            Turn1Expectation(served_model="claude-opus-5-5", expected_skill="core:review-work"),
        )
        self.assertFalse(incomplete.ok)
        self.assertIn("tool_result", incomplete.reason)

        # Full matching receipt passes.
        good = verify_turn1_events(
            [
                {"type": "system", "subtype": "init", "model": "claude-opus-5-5"},
                {"type": "tool_use", "id": "c1", "name": "Skill", "input": {"skill": "core:review-work"}},
                {"type": "tool_result", "tool_use_id": "c1", "is_error": False, "content": "loaded"},
                {"type": "result"},
            ],
            Turn1Expectation(
                served_model="claude-opus-5-5",
                expected_skill="core:review-work",
                compaction_mode="on",
                compaction_window="400k",
            ),
            observed_env={"BOARD_NO_FAILOVER": "1", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400k"},
        )
        self.assertTrue(good.ok, good.reason)

        # Served model mismatch fails.
        wrong_model = verify_turn1_events(
            [{"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"}, {"type": "result"}],
            Turn1Expectation(served_model="claude-opus-5-5"),
        )
        self.assertFalse(wrong_model.ok)
        self.assertIn("served model mismatch", wrong_model.reason)

        # No-skill control rejects Skill invocation.
        leaked_skill = verify_turn1_events(
            [
                {"type": "system", "subtype": "init", "model": "claude-opus-5-5"},
                {"type": "tool_use", "id": "c1", "name": "Skill", "input": {"skill": "core:review-work"}},
                {"type": "tool_result", "tool_use_id": "c1", "is_error": False, "content": "ok"},
                {"type": "result"},
            ],
            Turn1Expectation(served_model="claude-opus-5-5", forbid_skills=True),
        )
        self.assertFalse(leaked_skill.ok)
        self.assertIn("no-skill control", leaked_skill.reason)

        # Compaction OFF requires DISABLE_AUTO_COMPACT=1.
        bad_comp = verify_turn1_events(
            [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}, {"type": "result"}],
            Turn1Expectation(compaction_mode="off"),
            observed_env={"BOARD_NO_FAILOVER": "1"},
        )
        self.assertFalse(bad_comp.ok)
        self.assertIn("DISABLE_AUTO_COMPACT", bad_comp.reason)

    def test_abort_controller_cancels_siblings_atomically(self) -> None:
        cancelled: list[str] = []
        ctrl = PreflightAbortController("E-002", self.evidence)
        ctrl.register_cancel(lambda: cancelled.append("sibling-a"))
        ok = ctrl.record_receipt("sonnet", "t1", Turn1Receipt(ok=False, reason="model drift"))
        self.assertFalse(ok)
        self.assertFalse(ctrl.can_dispatch())
        self.assertEqual(cancelled, ["sibling-a"])

    def test_worktree_sha_check(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
        (repo / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo), text=True).strip()
        ok, reason, got, clean = verify_worktree(repo, sha, require_clean=True)
        self.assertTrue(ok, reason)
        self.assertEqual(got, sha)
        self.assertTrue(clean)
        ok_bad, reason_bad, _, _ = verify_worktree(repo, "0" * 40, require_clean=True)
        self.assertFalse(ok_bad)
        self.assertIn("SHA mismatch", reason_bad)

    def test_fleet_mode_no_failover(self) -> None:
        with mock.patch.dict(os.environ, {"BOARD_FLEET_MODE": "1", "BOARD_NO_FAILOVER": "1"}, clear=False):
            self.assertTrue(app.fleet_mode())
            self.assertFalse(continuity.failover("T1", {"engine": "claude"}, {}, {"kind": "limit"}))
            self.assertFalse(reviews.engine_fallback("T1", {"kind": "review"}, {}, {"kind": "limit"}, "claude"))

    def test_paired_rule_arithmetic_and_budget_cap_stop(self) -> None:
        verdict, nums = runner.evaluate_paired_rule(
            "reject if Opus wins 21 or more of 30 pairs; adopt if not and cost ratio <= 0.6; else inconclusive",
            control_wins=14,
            variant_wins=11,
            ties=5,
            control_cost=100.0,
            variant_cost=41.0,
        )
        self.assertEqual(verdict, "confirmed")
        self.assertEqual(nums["cost_ratio"], 0.41)

        verdict_rej, _ = runner.evaluate_paired_rule(
            "reject if Opus wins 21 or more of 30 pairs; adopt if not and cost ratio <= 0.6; else inconclusive",
            control_wins=21,
            variant_wins=5,
            ties=4,
            control_cost=100.0,
            variant_cost=40.0,
        )
        self.assertEqual(verdict_rej, "refuted")

        # Verify $1 cap stops a run mid-schedule.
        tight_spec = load_spec(ROOT / "docs" / "experiments" / "E-002" / "spec.yaml")
        tight = type(tight_spec)(**{**tight_spec.__dict__, "budget": {**tight_spec.budget, "usd": 1.0}})
        calls = 0

        def exec_cost(_task: dict, _arm: str, _cfg: dict) -> dict:
            nonlocal calls
            calls += 1
            return {"passed": True, "cost_usd": 0.6}

        res = runner.run_paired_tasks(
            tight,
            [{"id": f"t{i}"} for i in range(5)],
            executor=exec_cost,
            probe=lambda _a, _c, _e: Turn1Receipt(ok=True, terminal_seen=True),
            ledger_path=self.ledger,
            evidence_dir=self.evidence,
        )
        self.assertLessEqual(calls, 2)
        self.assertGreaterEqual(res.spent["usd"], 1.0)

    def test_vps_plan_uses_reserved_7840_range(self) -> None:
        plan = exp_fleet.vps_dispatch_plan("board-2", "E-002", {"control": {}, "sonnet": {}})
        self.assertEqual(plan["port_range"], "7840-7849")
        self.assertEqual(set(plan["arms"].values()), {7840, 7841})
        self.assertEqual(plan["env_flags"]["BOARD_FLEET_MODE"], "1")
        self.assertEqual(plan["env_flags"]["BOARD_NO_FAILOVER"], "1")

    def test_compaction_telemetry_extraction(self) -> None:
        log = self.tmp / "run.jsonl"
        rows = [
            {"type": "system", "subtype": "compact_boundary", "compact_metadata": {"pre_tokens": 410000, "post_tokens": 35000}},
            {"usage": {"cache_read_input_tokens": 10000, "cache_creation_input_tokens": 80000}},
            {"usage": {"cache_read_input_tokens": 90000, "cache_creation_input_tokens": 2000}},
        ]
        log.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        metrics = runner.extract_compaction_metrics(log)
        self.assertEqual(metrics["compact_events"], 1)
        self.assertEqual(metrics["pre_tokens"], [410000])
        self.assertEqual(metrics["post_tokens"], [35000])
        self.assertEqual(metrics["cold_rewrites"], 1)


if __name__ == "__main__":
    unittest.main()
