"""Tests for Experiment Engine v1: specs, budgets, Turn-1 preflight abort gate, stamps, fleet mode and runner."""
from __future__ import annotations

import dataclasses
import functools
import json
import os
import pathlib
import re
import runpy
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-exp-engine-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "no-settings.json")
os.environ["BOARD_DOTENV"] = "0"
sys.path.insert(0, str(ROOT))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import app, compaction, continuity, generations, reviews, store, usage
from board.experiments import (
    BudgetCaps,
    BudgetSnapshot,
    PreflightAbortController,
    Turn1Expectation,
    Turn1Receipt,
    check_budget,
    check_stop_rules,
    collect_compaction_summary,
    count_gh_calls,
    expectation_for_arm,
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
            spec = load_spec(ROOT / "tests" / "fixtures" / "experiments" / exp_id / "spec.yaml")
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

    def test_generations_knobs_strip_pi_gate_and_board_run_env_vars(self) -> None:
        injected = {
            "BOARD_PI_GATE": '{"argv":["python"],"rules":{}}',
            "BOARD_RUN_THREAD": "T42",
            "BOARD_RUN_ID": "run-abc",
            "BOARD_COMPACTION_MODE": "boundary",
        }
        with mock.patch.dict(os.environ, injected, clear=False):
            knobs = generations._knobs()
            fp = generations.fingerprint()
        self.assertNotIn("BOARD_PI_GATE", knobs)
        self.assertNotIn("BOARD_RUN_THREAD", knobs)
        self.assertNotIn("BOARD_RUN_ID", knobs)
        self.assertEqual(knobs.get("BOARD_COMPACTION_MODE"), "boundary")
        self.assertNotIn("BOARD_PI_GATE", fp["knobs"])
        self.assertNotIn("BOARD_RUN_THREAD", fp["knobs"])
        self.assertNotIn("BOARD_RUN_ID", fp["knobs"])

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
        spec = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "E-002" / "spec.yaml")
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

        # Compaction OFF requires BOARD_COMPACTION_MODE=off or DISABLE_AUTO_COMPACT=1 and no window override.
        bad_comp = verify_turn1_events(
            [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}, {"type": "result"}],
            Turn1Expectation(compaction_mode="off"),
            observed_env={"BOARD_NO_FAILOVER": "1"},
        )
        self.assertFalse(bad_comp.ok)
        self.assertIn("BOARD_COMPACTION_MODE=off", bad_comp.reason)

        good_comp_off = verify_turn1_events(
            [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}, {"type": "result"}],
            Turn1Expectation(compaction_mode="off"),
            observed_env={"BOARD_NO_FAILOVER": "1", "BOARD_COMPACTION_MODE": "off"},
        )
        self.assertTrue(good_comp_off.ok, good_comp_off.reason)

        # Boundary mode derived from E-004 arm checks BOARD_COMPACTION_MODE and CLAUDE_CODE_AUTO_COMPACT_WINDOW.
        e004 = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "E-004" / "spec.yaml")
        exp_boundary = expectation_for_arm(e004.arms["boundary"])
        self.assertEqual(exp_boundary.compaction_mode, "boundary")
        self.assertEqual(exp_boundary.compaction_window, "400000")
        good_boundary = verify_turn1_events(
            [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}, {"type": "result"}],
            exp_boundary,
            observed_env={
                "BOARD_NO_FAILOVER": "1",
                "BOARD_COMPACTION_MODE": "boundary",
                "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000",
            },
        )
        self.assertTrue(good_boundary.ok, good_boundary.reason)
        wrong_mode = verify_turn1_events(
            [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}, {"type": "result"}],
            exp_boundary,
            observed_env={
                "BOARD_NO_FAILOVER": "1",
                "BOARD_COMPACTION_MODE": "pre_idle",
                "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000",
            },
        )
        self.assertFalse(wrong_mode.ok)
        self.assertIn("compaction mode mismatch", wrong_mode.reason)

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
        tight_spec = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "E-002" / "spec.yaml")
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

    def test_e004_compaction_settings_env_and_usage_summary_integration(self) -> None:
        e004 = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "E-004" / "spec.yaml")
        ctrl_settings = exp_fleet._arm_settings({}, e004.arms["control"], use_fixture=False, exp_id="E-004", arm_name="control")
        bnd_settings = exp_fleet._arm_settings({}, e004.arms["boundary"], use_fixture=False, exp_id="E-004", arm_name="boundary")
        ctrl_cfg = compaction.settings(raw_settings=ctrl_settings["compaction"])
        bnd_cfg = compaction.settings(raw_settings=bnd_settings["compaction"])
        self.assertEqual(ctrl_cfg.mode, "off")
        self.assertEqual(ctrl_cfg.experiment_arm, "E-004:control")
        self.assertEqual(bnd_cfg.mode, "boundary")
        self.assertEqual(bnd_cfg.boundary_threshold_tokens, 275_000)
        self.assertEqual(bnd_cfg.claude_auto_compact_window, 400_000)
        self.assertTrue(bnd_cfg.claude_use_cli_flag)
        self.assertEqual(bnd_cfg.experiment_arm, "E-004:boundary")

        ctrl_env = exp_fleet._build_env(
            name="E-004-control-0",
            exp_id="E-004",
            arm="control",
            port=7900,
            data_dir=self.tmp / "ctrl-data",
            settings_file=self.tmp / "ctrl-settings.json",
            policy_file=self.tmp / "policy.json",
            authority_file=self.tmp / "authority.md",
            use_fixture=True,
            fake_gh_env={},
            arm_cfg=e004.arms["control"],
            base_env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "999999"},
        )
        self.assertEqual(ctrl_env["BOARD_COMPACTION_MODE"], "off")
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", ctrl_env)

        bnd_env = exp_fleet._build_env(
            name="E-004-boundary-0",
            exp_id="E-004",
            arm="boundary",
            port=7901,
            data_dir=self.tmp / "bnd-data",
            settings_file=self.tmp / "bnd-settings.json",
            policy_file=self.tmp / "policy.json",
            authority_file=self.tmp / "authority.md",
            use_fixture=True,
            fake_gh_env={},
            arm_cfg=e004.arms["boundary"],
            base_env={},
        )
        self.assertEqual(bnd_env["BOARD_COMPACTION_MODE"], "boundary")
        self.assertEqual(bnd_env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "400000")

        # Write real usage + compaction events through board.usage and aggregate via runner.
        ctrl_dir = self.tmp / "arm-control"
        bnd_dir = self.tmp / "arm-boundary"
        ctrl_dir.mkdir()
        bnd_dir.mkdir()
        with mock.patch.object(usage, "LEDGER", bnd_dir / "usage.jsonl"):
            with mock.patch.dict(os.environ, {"BOARD_EXP_ID": "E-004", "BOARD_EXP_ARM": "boundary"}, clear=False):
                usage.record_start("T1", "r1", {"cwd": str(self.tmp), "engine": "claude", "compaction": e004.arms["boundary"]["compaction"]})
                (bnd_dir / "usage.jsonl").open("a", encoding="utf-8").write(
                    json.dumps({"ev": "end", "run": "r1", "at": 100.0, "use": {"claude-opus-5-5": {"in": 60_000, "cw": 0, "out": 40_000, "cr": 100_000}}}) + "\n"
                )
                usage.record_compaction(
                    "T1",
                    "c1",
                    engine="claude",
                    model="claude-opus-5-5",
                    trigger="boundary",
                    mode="boundary",
                    ok=True,
                    cache_state="warm",
                    pre_context_tokens=310_000,
                    post_context_tokens=42_000,
                    overhead_tokens={"in": 1_000, "cw": 38_000, "out": 8_000, "cr": 300_000, "total": 47_000},
                    overhead_usd=0.526,
                )
        summary = collect_compaction_summary([ctrl_dir, bnd_dir])
        self.assertEqual(summary["totals"]["compactions"], 1)
        self.assertEqual(summary["totals"]["warm"], 1)
        self.assertAlmostEqual(summary["totals"]["overhead_usd"], 0.526, places=4)
        self.assertAlmostEqual(summary["totals"]["compaction_token_share"], 47_000 / 147_000, places=4)
        self.assertEqual(summary["by_arm"][0]["arm"], "E-004:boundary")

        # Runner attaches #1538 compaction summary automatically on E-004 paired runs.
        res = runner.run_paired_tasks(
            e004,
            [{"id": f"t{i}"} for i in range(15)],  # 15 tasks x 2 repeats = the 30 pairs the rule names
            executor=lambda _t, arm, _c: {"passed": True, "cost_usd": 1.0 if arm == "control" else 0.7},
            probe=lambda arm, _c, expect: verify_turn1_events(
                [{"type": "system", "subtype": "init"}, {"type": "result"}],
                expect,
                observed_env=(
                    {"BOARD_NO_FAILOVER": "1", "BOARD_COMPACTION_MODE": "off"}
                    if arm == "control"
                    else {"BOARD_NO_FAILOVER": "1", "BOARD_COMPACTION_MODE": "boundary", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000"}
                ),
            ),
            ledger_path=self.ledger,
            evidence_dir=self.evidence,
            arm_data_dirs=[ctrl_dir, bnd_dir],
        )
        self.assertEqual(res.verdict, "confirmed")
        self.assertEqual(res.numbers["compaction"]["totals"]["compactions"], 1)
        self.assertEqual(res.numbers["compaction"]["by_arm"][0]["arm"], "E-004:boundary")

    # --- audit hardening: production guard, verdict integrity, budget stops, isolation -------------------------

    def _write_policy(self, **fields: object) -> pathlib.Path:
        path = self.tmp / "policy.json"
        path.write_text(json.dumps(fields), encoding="utf-8")
        return path

    def test_spec_rejects_production_names_declared_in_policy(self) -> None:
        spec = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "E-002" / "spec.yaml")
        guarded = dataclasses.replace(spec, workload={**spec.workload, "repo": "Acme-Billing-Core"})
        policy_path = self._write_policy(production_names=["acme-billing-core"])
        with mock.patch.dict(os.environ, {"BOARD_POLICY": str(policy_path)}):
            errs = validate_spec(guarded)
            clean = validate_spec(spec)
        self.assertTrue(any("acme-billing-core" in e and "forbidden" in e for e in errs), errs)
        self.assertEqual(clean, [])

    def test_paired_rule_cannot_confirm_below_the_named_sample_size(self) -> None:
        rule = "reject if Opus wins 21 or more of 30 pairs; adopt if not and cost ratio <= 0.6; else inconclusive"
        verdict, nums = runner.evaluate_paired_rule(
            rule, control_wins=1, variant_wins=2, ties=2, control_cost=10.0, variant_cost=1.0
        )
        self.assertEqual(verdict, "inconclusive")
        self.assertEqual(nums["required_pairs"], 30)
        verdict, _ = runner.evaluate_paired_rule(
            "adopt if variant wins significantly",
            control_wins=0, variant_wins=6, ties=0, control_cost=1.0, variant_cost=1.0, min_pairs=30,
        )
        self.assertEqual(verdict, "inconclusive")
        verdict, _ = runner.evaluate_paired_rule(
            "adopt if variant wins significantly",
            control_wins=0, variant_wins=6, ties=0, control_cost=1.0, variant_cost=1.0,
        )
        self.assertEqual(verdict, "confirmed")

    def _small_spec(self, tasks: int, **budget: float):
        base = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "E-002" / "spec.yaml")
        return dataclasses.replace(
            base,
            workload={**base.workload, "repeats": 1, "task_count": tasks},
            case_study=True,
            budget={**base.budget, **budget},
        )

    def _run_small(self, spec, executor):
        return runner.run_paired_tasks(
            spec,
            [{"id": f"t{i}"} for i in range(int(spec.workload["task_count"]))],
            executor=executor,
            probe=lambda _a, _c, _e: Turn1Receipt(ok=True, terminal_seen=True),
            ledger_path=self.ledger,
            evidence_dir=self.evidence,
        )

    def test_budget_stop_before_required_pairs_is_inconclusive_not_confirmed(self) -> None:
        spec = self._small_spec(5, usd=1.0)
        res = self._run_small(spec, lambda _t, arm, _c: {"passed": arm != "control", "cost_usd": 0.3 if arm != "control" else 1.0})
        self.assertEqual(res.verdict, "inconclusive")
        self.assertLess(res.numbers["pairs"], res.numbers["expected_pairs"])
        self.assertIn("budget cap hit", res.reason)

    def test_final_slot_lost_runs_invalidate_the_run(self) -> None:
        spec = self._small_spec(4)  # 8 slots: the 20% lost-run limit is first exceeded by the final slot
        calls = {"n": 0}

        def executor(_t: dict, _arm: str, _c: dict) -> dict:
            calls["n"] += 1
            return {"passed": True, "cost_usd": 0.01, "lost": calls["n"] >= 7}

        res = self._run_small(spec, executor)
        self.assertEqual(calls["n"], 8)
        self.assertEqual(res.verdict, "invalid")
        self.assertIn("lost runs exceeded 20%", res.reason)

    def test_final_slot_budget_overrun_is_recorded(self) -> None:
        spec = self._small_spec(2, usd=1.0)  # 4 slots; only the final one crosses the cap
        calls = {"n": 0}

        def executor(_t: dict, _arm: str, _c: dict) -> dict:
            calls["n"] += 1
            return {"passed": True, "cost_usd": 2.0 if calls["n"] == 4 else 0.1}

        res = self._run_small(spec, executor)
        self.assertEqual(calls["n"], 4)
        self.assertIn("budget cap hit: usd", res.reason)
        rows = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["status"], "stopped")

    def test_real_run_cap_stops_dispatch_and_hits_the_cap_exactly(self) -> None:
        spec = self._small_spec(5, max_real_runs=2)
        calls = {"n": 0}

        def executor(_t: dict, _arm: str, _c: dict) -> dict:
            calls["n"] += 1
            return {"passed": True, "cost_usd": 0.01, "real_run": True}

        res = self._run_small(spec, executor)
        self.assertEqual(calls["n"], 2)
        self.assertIn("real_runs", res.reason)
        self.assertEqual(res.verdict, "inconclusive")
        self.assertEqual(BudgetCaps.from_dict(spec.budget).max_real_runs, 2)

    def test_behaviour_hash_ignores_venv_git_and_local_settings(self) -> None:
        root = self.tmp / "checkout"
        (root / ".venv" / "lib").mkdir(parents=True)
        (root / ".git").mkdir()
        (root / "node_modules" / "x").mkdir(parents=True)
        (root / "board-data").mkdir()
        (root / "board").mkdir()
        (root / "board" / "core.py").write_text("X = 1\n", encoding="utf-8")
        base = generations._behaviour_hash(root)
        for rel, body in (
            (".venv/lib/dep.py", "Y = 1\n"),
            (".git/hooks.py", "Z = 1\n"),
            ("node_modules/x/i.json", "{}"),
            ("board-data/state.json", "{}"),
            ("policy.json", '{"production_names": ["a"]}'),
            ("board-settings.json", '{"agents": "x"}'),
            ("authority.md", "# mine"),
            ("data/ledger.json", "{}"),
        ):
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        self.assertEqual(generations._behaviour_hash(root), base)
        (root / "board" / "core.py").write_text("X = 2\n", encoding="utf-8")
        self.assertNotEqual(generations._behaviour_hash(root), base)

    def test_replay_script_cannot_escape_the_repository(self) -> None:
        repo = self.tmp / "replay-repo"
        repo.mkdir()
        marker = self.tmp / "ran.txt"
        outside = self.tmp / "outside.py"
        outside.write_text(f"import pathlib; pathlib.Path({str(marker)!r}).write_text('x')\n", encoding="utf-8")
        base = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "E-001" / "spec.yaml")
        (repo / "link.py").symlink_to(outside) if os.name == "posix" else None
        attempts = ["../outside.py", str(outside)] + (["link.py"] if os.name == "posix" else [])
        for rel in attempts:
            spec = dataclasses.replace(base, workload={"replay": rel})
            res = runner.run_replay(spec, repo_root=repo, ledger_path=self.ledger)
            self.assertEqual(res.verdict, "invalid", rel)
            self.assertIn("escapes the repository", res.reason)
        self.assertFalse(marker.exists())

    def test_turn1_tuple_format_skill_events_are_paired_and_checked(self) -> None:
        expect = Turn1Expectation(expected_skill="core:review-work")
        good = verify_turn1_events(
            [
                ("t", "tool_use Skill", json.dumps({"skill": "core:review-work"})),
                ("t", "tool_result", "loaded"),
                {"type": "result"},
            ],
            expect,
            observed_env={"BOARD_NO_FAILOVER": "1"},
        )
        self.assertTrue(good.ok, good.reason)
        self.assertEqual(good.skills_succeeded, ("core:review-work",) if isinstance(good.skills_succeeded, tuple) else ["core:review-work"])
        no_result = verify_turn1_events(
            [("t", "tool_use Skill", json.dumps({"skill": "core:review-work"})), {"type": "result"}],
            expect,
            observed_env={"BOARD_NO_FAILOVER": "1"},
        )
        self.assertFalse(no_result.ok)
        self.assertIn("tool_result", no_result.reason)
        unreadable = verify_turn1_events(
            [("t", "tool_use Skill", "not json"), {"type": "result"}], expect, observed_env={"BOARD_NO_FAILOVER": "1"}
        )
        self.assertFalse(unreadable.ok)
        self.assertIn("without a readable skill name", unreadable.reason)
        errored = verify_turn1_events(
            [
                ("t", "tool_use Skill", {"skill": "core:review-work"}),
                ("t", "tool_result", "Unknown skill: core:review-work"),
                {"type": "result"},
            ],
            expect,
            observed_env={"BOARD_NO_FAILOVER": "1"},
        )
        self.assertFalse(errored.ok)

    def test_turn1_fails_closed_when_no_failover_is_not_observed(self) -> None:
        events = [{"type": "system", "subtype": "init"}, {"type": "result"}]
        for env in (None, {}, {"BOARD_COMPACTION_MODE": "off"}):
            rec = verify_turn1_events(events, Turn1Expectation(), observed_env=env)
            self.assertFalse(rec.ok)
            self.assertIn("BOARD_NO_FAILOVER not observed", rec.reason)
        self.assertTrue(verify_turn1_events(events, Turn1Expectation(), observed_env={"BOARD_NO_FAILOVER": "1"}).ok)
        self.assertTrue(verify_turn1_events(events, Turn1Expectation(no_failover=False)).ok)

    def test_arm_without_compaction_does_not_inherit_compaction_env(self) -> None:
        leak = {
            "BOARD_COMPACTION_MODE": "boundary",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000",
            "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50",
            "DISABLE_AUTO_COMPACT": "1",
            "KEEP_ME": "yes",
        }
        env = exp_fleet._build_env(
            name="E-002-control-0", exp_id="E-002", arm="control", port=7900, data_dir=self.tmp / "d",
            settings_file=self.tmp / "s.json", policy_file=self.tmp / "p.json", authority_file=self.tmp / "a.md",
            use_fixture=True, fake_gh_env={}, arm_cfg={"effort": "low"}, base_env=leak,
        )
        for key in leak:
            if key != "KEEP_ME":
                self.assertNotIn(key, env)
        self.assertEqual(env["KEEP_ME"], "yes")
        env_on = exp_fleet._build_env(
            name="n", exp_id="E-004", arm="boundary", port=7901, data_dir=self.tmp / "d",
            settings_file=self.tmp / "s.json", policy_file=self.tmp / "p.json", authority_file=self.tmp / "a.md",
            use_fixture=True, fake_gh_env={}, arm_cfg={"compaction": "boundary"}, base_env=leak,
        )
        self.assertEqual(env_on["BOARD_COMPACTION_MODE"], "boundary")

    def test_remote_ports_are_tracked_across_experiments_and_released(self) -> None:
        home = self.tmp / "remote-home"
        first = exp_fleet.vps_dispatch_plan("board-2", "E-002", {"control": {}, "sonnet": {}}, fleet_home=home)
        second = exp_fleet.vps_dispatch_plan("board-2", "E-004", {"control": {}, "boundary": {}}, fleet_home=home)
        self.assertEqual(set(first["arms"].values()), {7840, 7841})
        self.assertEqual(set(second["arms"].values()), {7842, 7843})
        again = exp_fleet.vps_dispatch_plan("board-2", "E-002", {"control": {}, "sonnet": {}}, fleet_home=home)
        self.assertEqual(again["arms"], first["arms"])
        other_target = exp_fleet.vps_dispatch_plan("board-3", "E-004", {"control": {}}, fleet_home=home)
        self.assertEqual(other_target["arms"], {"control": 7840})
        exp_fleet.down(home, exp_id="E-002")
        third = exp_fleet.vps_dispatch_plan("board-2", "AA-001", {"a": {}, "b": {}}, fleet_home=home)
        self.assertEqual(set(third["arms"].values()), {7840, 7841})
        with self.assertRaises(exp_fleet.ExpFleetError):
            exp_fleet.vps_dispatch_plan("board-2", "E-009", {f"a{i}": {} for i in range(7)}, fleet_home=home)

    def test_experiment_state_refuses_production_data_and_ports(self) -> None:
        for bad in (ROOT / "data", ROOT / "data" / "exp-fleet", self.tmp / "board-data", self.tmp / "board-data" / "x"):
            with self.assertRaises(exp_fleet.ExpFleetError):
                exp_fleet.reject_production_data(bad, ROOT)
        ok = exp_fleet.reject_production_data(self.tmp / "scratch", ROOT)
        self.assertEqual(ok, (self.tmp / "scratch").resolve())
        for start, end in ((7820, 7820), (7821, 7830), (7810, 7825)):
            with self.assertRaises(exp_fleet.ExpFleetError):
                exp_fleet.allocate_port(set(), start=start, end=end)

    def test_experiment_clis_default_outside_production_and_reject_it(self) -> None:
        for name in ("exp_fleet.py", "experiment.py"):
            ns = runpy.run_path(str(ROOT / "scripts" / name), run_name="not_main")
            self.assertIn("main", ns)
        default_fleet = exp_fleet.default_home("fleet")
        default_data = exp_fleet.default_home("data")
        for d in (default_fleet, default_data):
            self.assertFalse(d.resolve().is_relative_to((ROOT / "data").resolve()))
        spec_path = ROOT / "tests" / "fixtures" / "experiments" / "E-002" / "spec.yaml"
        fleet_cli = ROOT / "scripts" / "exp_fleet.py"
        proc = subprocess.run(
            [sys.executable, "-I", str(fleet_cli), "--fleet-home", str(ROOT / "data" / "exp-fleet"), "status"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("production data", proc.stderr)
        proc = subprocess.run(
            [sys.executable, "-I", str(ROOT / "scripts" / "experiment.py"), "--data", str(ROOT / "data"), "check", str(spec_path)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("production data", proc.stderr)
        # E-002 has 2 arms and a boards cap of 4: 3 copies would need 6 boards and must not launch anything.
        home = self.tmp / "cap-home"
        proc = subprocess.run(
            [sys.executable, "-I", str(fleet_cli), "--fleet-home", str(home), "up", str(spec_path), "--copies", "3"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("exceeds budget boards cap 4", proc.stderr)
        self.assertEqual(exp_fleet.status(home), [])

    def _fake_repo(self, name: str, *, child_pid_file: pathlib.Path | None = None) -> pathlib.Path:
        repo = self.tmp / name
        repo.mkdir()
        child = ""
        if child_pid_file is not None:
            child = (
                "import subprocess, sys, pathlib\n"
                "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                f"pathlib.Path({str(child_pid_file)!r}).write_text(str(kid.pid))\n"
            )
        (repo / "server.py").write_text(
            "import http.server, json, os\n" + child +
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        body = json.dumps({'ok': True, 'running': 'fake'}).encode()\n"
            "        self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "    def log_message(self, *a): pass\n"
            "http.server.HTTPServer(('127.0.0.1', int(os.environ['BOARD_PORT'])), H).serve_forever()\n",
            encoding="utf-8",
        )
        return repo

    @unittest.skipUnless(os.name == "posix", "process groups are a POSIX feature")
    def test_fleet_down_stops_the_process_group_and_refuses_a_recycled_pid(self) -> None:
        kid_file = self.tmp / "kid.pid"
        repo = self._fake_repo("grp-repo", child_pid_file=kid_file)
        home = self.tmp / "grp-home"
        boards = exp_fleet.up(
            exp_id="E-900", arms={"a": {}}, fleet_home=home, repo_root=repo, use_fake_gh=False,
            port_start=7930, port_end=7939,
        )
        pid = boards[0]["pid"]
        deadline = time.monotonic() + 10
        while not kid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        kid = int(kid_file.read_text(encoding="utf-8"))
        self.assertEqual(os.getpgid(pid), pid)
        self.assertEqual(os.getpgid(kid), pid)
        self.assertTrue(boards[0]["identity"])
        # A registry entry whose pid was recycled by another process must not be killed.
        reg = exp_fleet.load_registry(home)
        reg["boards"]["E-900-a-0"]["identity"] = "1"
        exp_fleet.save_registry(home, reg)
        exp_fleet.down(home, exp_id="E-900")
        self.assertTrue(exp_fleet._pid_alive(pid))
        reg["boards"]["E-900-a-0"]["identity"] = boards[0]["identity"]
        exp_fleet.save_registry(home, reg)
        exp_fleet.down(home, exp_id="E-900")
        end = time.monotonic() + 10
        while (exp_fleet._pid_alive(pid) or exp_fleet._pid_alive(kid)) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(exp_fleet._pid_alive(pid))
        self.assertFalse(exp_fleet._pid_alive(kid))

    @unittest.skipUnless(os.name == "posix", "process groups are a POSIX feature")
    def test_fleet_up_rolls_back_started_arms_when_a_later_arm_fails(self) -> None:
        repo = self._fake_repo("rb-repo")
        home = self.tmp / "rb-home"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with self.assertRaises(exp_fleet.ExpFleetError):
            exp_fleet.up(
                exp_id="E-901", arms={"a": {}, "b": {}}, fleet_home=home, repo_root=repo, use_fake_gh=False,
                port_start=port, port_end=port,  # one port: the second arm cannot be placed
            )
        self.assertEqual(exp_fleet.load_registry(home)["boards"], {})
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()

    def test_store_orphan_start_notes_do_not_corrupt_reviews_import(self) -> None:
        """Startup orphan decision logging must not trigger a circular reviews import via generations."""
        data_dir = self.tmp / "orphan-import-data"
        data_dir.mkdir()
        (data_dir / "state.json").write_text(
            json.dumps({
                "threads": {
                    "T06": {
                        "id": "T06",
                        "status": "working",
                        "run": "idle",
                        "driver": "board",
                        "cwd": str(self.tmp),
                        "engine": "claude",
                    }
                },
                "messages": [{"id": "q1", "thread": "T06", "text": "hi", "state": "queued", "at": "2026-12-22T10:00:00Z"}],
                "permissions": [],
            }),
            encoding="utf-8",
        )
        code = (
            "import os, pathlib, sys; "
            "sys.path.insert(0, sys.argv[1]); "
            "import board.adopt as adopt, board.peers as peers; "
            "peers.started = lambda pid: 1.0; "
            "adopt.run_roots = lambda skip=(): [('T06', os.getpid(), sys.argv[2], 'a1b2c3d4', 1.0)]; "
            "import board.app, board.runs, board.plugins.core.orchestration.reviews; "
            "assert board.runs.reviews is board.plugins.core.orchestration.reviews; "
            "assert hasattr(board.runs.reviews, 'verdict_before_stop'); "
            "print('OK')"
        )
        env = {**os.environ, "BOARD_DATA": str(data_dir), "BOARD_DOTENV": "0"}
        done = subprocess.run(
            [sys.executable, "-I", "-c", code, str(ROOT), str(data_dir / "T06-a1b2c3d4.jsonl")],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
        self.assertIn("OK", done.stdout)

    # --- live E2E bug fixes: concurrency, teardown, env scrub/fixture, cookie auth, YAML 1.2, pre-canary budget ---

    def test_yaml12_unquoted_off_on_arm_keys_and_scalars_stay_strings(self) -> None:
        from board.experiments import spec as exp_spec

        text = "\n".join([
            "id: E-004",
            "title: Unquoted off and on arms stay strings",
            "hypothesis: Compaction on reduces cost by at least twenty percent over off",
            "factor: {setting: compaction}",
            "arms:",
            "  off: {compaction: {mode: off, claude_use_cli_flag: false}}",
            "  on: {compaction: {mode: on, claude_use_cli_flag: true}}",
            "workload: {tasks: synthetic, rev: 1, repeats: 2, task_count: 10}",
            "primary: cost per accepted thread",
            "rule: adopt if better",
            "budget: {usd: 10, window_share: 0.1, gh_calls: 0, boards: 2, hours: 1}",
        ])
        spec_path = self.tmp / "off-on.yaml"
        spec_path.write_text(text, encoding="utf-8")
        loaded = load_spec(spec_path)
        self.assertEqual(list(loaded.arms.keys()), ["off", "on"])
        self.assertEqual(loaded.arms["off"]["compaction"]["mode"], "off")
        self.assertEqual(loaded.arms["on"]["compaction"]["mode"], "on")
        self.assertIs(loaded.arms["off"]["compaction"]["claude_use_cli_flag"], False)
        self.assertIs(loaded.arms["on"]["compaction"]["claude_use_cli_flag"], True)
        self.assertEqual(validate_spec(loaded), [])

        # Zero-dependency fallback parser matches YAML 1.2 semantics too.
        subset = exp_spec._parse_yaml_subset(text)
        self.assertEqual(list(subset["arms"].keys()), ["off", "on"])
        self.assertEqual(subset["arms"]["off"]["compaction"]["mode"], "off")
        self.assertIs(subset["arms"]["off"]["compaction"]["claude_use_cli_flag"], False)
        self.assertIs(subset["arms"]["on"]["compaction"]["claude_use_cli_flag"], True)

    def test_build_env_scrubs_parent_agent_session_vars_before_arm_knobs(self) -> None:
        parent_env = {
            "CLAUDE_CODE_SESSION_ID": "sess-123",
            "CLAUDE_CODE_MESSAGING_TOKEN": "tok-abc",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "999999",
            "ANTHROPIC_SESSION_ID": "anth-sess",
            "ANTHROPIC_API_KEY": "keep-api-key",
            "CODEX_THREAD_ID": "codex-t1",
            "CODEX_SESSION_ID": "codex-s1",
            "AGY_SESSION_ID": "agy-s1",
            "BOARD_AGENT_RUN": "T99",
            "KEEP_ME": "yes",
        }
        e004 = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "E-004" / "spec.yaml")
        env = exp_fleet._build_env(
            name="E-004-boundary-0",
            exp_id="E-004",
            arm="boundary",
            port=7910,
            data_dir=self.tmp / "scrub-data",
            settings_file=self.tmp / "s.json",
            policy_file=self.tmp / "p.json",
            authority_file=self.tmp / "a.md",
            use_fixture=True,
            fake_gh_env={},
            arm_cfg=e004.arms["boundary"],
            base_env=parent_env,
        )
        for leaked in (
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_MESSAGING_TOKEN",
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "ANTHROPIC_SESSION_ID",
            "CODEX_THREAD_ID",
            "CODEX_SESSION_ID",
            "AGY_SESSION_ID",
            "BOARD_AGENT_RUN",
        ):
            self.assertNotIn(leaked, env, f"parent var {leaked} leaked into fleet board env")
        # Arm experiment knobs are re-applied after scrubbing; unrelated keys stay intact.
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "400000")
        self.assertEqual(env["BOARD_COMPACTION_MODE"], "boundary")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "keep-api-key")
        self.assertEqual(env["KEEP_ME"], "yes")
        # Fixture-only boards fail closed on non-fixture engine CLIs.
        self.assertTrue(env["BOARD_CLAUDE"].endswith(".cmd"))
        self.assertTrue(env["BOARD_PI"].endswith(".cmd"))
        self.assertTrue(env["BOARD_AGY"].endswith(".cmd"))
        self.assertEqual(env["BOARD_AUTO_PROVISION_CODEX_CLOUD"], "0")

    def test_fixture_only_enforcement_blocks_claude_briefs_in_fleet_and_runner(self) -> None:
        # Fleet send_http blocks briefs requesting real engines or cloud on fixture boards.
        fixture_entry = {"name": "AA-001-control-0", "port": 7999, "use_fixture": True}
        with self.assertRaises(exp_fleet.ExpFleetError) as cm:
            exp_fleet.send_http(fixture_entry, "/api/threads/new", {"engine": "claude", "first_message": "hi"})
        self.assertIn("fixture-only", str(cm.exception))
        with self.assertRaises(exp_fleet.ExpFleetError):
            exp_fleet.send_http(fixture_entry, "/api/threads/new", {"brief": {"engine": "codex"}, "first_message": "hi"})
        with self.assertRaises(exp_fleet.ExpFleetError):
            exp_fleet.send_http(fixture_entry, "/api/threads/new", {"cloud": True, "first_message": "hi"})

        # Runner blocks non-fixture task briefs under $0 cap or BOARD_FIXTURE_AGENT=1 before any probe runs.
        aa_spec = load_spec(ROOT / "tests" / "fixtures" / "experiments" / "AA-001" / "spec.yaml")
        probes = 0
        execs = 0

        def probe(_a: str, _c: dict, _e: Turn1Expectation) -> Turn1Receipt:
            nonlocal probes
            probes += 1
            return Turn1Receipt(ok=True, terminal_seen=True)

        def executor(_t: dict, _a: str, _c: dict) -> dict:
            nonlocal execs
            execs += 1
            return {"passed": True, "cost_usd": 0.0}

        res = runner.run_paired_tasks(
            aa_spec,
            [{"id": "t1", "engine": "claude"}],
            executor=executor,
            probe=probe,
            ledger_path=self.ledger,
            evidence_dir=self.evidence,
        )
        self.assertEqual(res.verdict, "invalid")
        self.assertIn("fixture-only", res.reason)
        self.assertEqual(probes, 0)
        self.assertEqual(execs, 0)

        # Also enforced under BOARD_FIXTURE_AGENT=1 even on a non-zero budget spec.
        paid_spec = self._small_spec(2, usd=50.0)
        with mock.patch.dict(os.environ, {"BOARD_FIXTURE_AGENT": "1"}, clear=False):
            res2 = runner.run_paired_tasks(
                paid_spec,
                [{"id": "t1", "brief": {"engine": "claude"}}],
                executor=executor,
                probe=probe,
                ledger_path=self.ledger,
                evidence_dir=self.evidence,
            )
        self.assertEqual(res2.verdict, "invalid")
        self.assertIn("fixture-only", res2.reason)
        self.assertEqual(probes, 0)
        self.assertEqual(execs, 0)

        # CLI refuses --real-engine when spec has $0 USD cap.
        fleet_cli = ROOT / "scripts" / "exp_fleet.py"
        aa_path = ROOT / "tests" / "fixtures" / "experiments" / "AA-001" / "spec.yaml"
        proc = subprocess.run(
            [sys.executable, "-I", str(fleet_cli), "--fleet-home", str(self.tmp / "fx-home"), "up", str(aa_path), "--real-engine"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--real-engine is forbidden", proc.stderr)

    def test_send_http_acquires_session_cookie_and_falls_back_to_relay(self) -> None:
        import http.server
        import threading

        seen: list[dict[str, str]] = []
        token = "sess-tok-12345"

        class CookieServer(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                port = self.server.server_address[1]
                self.send_response(303)
                self.send_header("Set-Cookie", f"board_session_{port}={token}; HttpOnly; SameSite=Strict; Path=/")
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                port = self.server.server_address[1]
                cookie = self.headers.get("Cookie") or ""
                origin = self.headers.get("Origin") or ""
                size = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(size).decode("utf-8")
                seen.append({"path": self.path, "cookie": cookie, "origin": origin, "body": raw})
                if f"board_session_{port}={token}" not in cookie or origin != f"http://127.0.0.1:{port}":
                    out = json.dumps({"error": "forbidden"}).encode("utf-8")
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                out = json.dumps({"ok": True, "echo": json.loads(raw)}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args: object) -> None:
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), CookieServer)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # The test HTTP server runs in this process: the entry names it as the launched board's process.
            me = {"pid": os.getpid(), "identity": exp_fleet._pid_identity(os.getpid())}
            entry = {"name": "E-900-a-0", "port": port, "use_fixture": True, **me}
            resp = exp_fleet.send_http(entry, "/api/stop-all", {"force": True})
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["echo"], {"force": True})
            self.assertEqual(seen[-1]["origin"], f"http://127.0.0.1:{port}")
            self.assertIn(f"board_session_{port}={token}", seen[-1]["cookie"])
        finally:
            srv.shutdown()
            srv.server_close()

        # Relay auth fallback when GET / refuses cookie handoff.
        relay_seen: list[str] = []
        data_dir = self.tmp / "relay-data"
        (data_dir / "runtime").mkdir(parents=True)
        (data_dir / "runtime" / "relay-key").write_text("a" * 64, encoding="utf-8")

        class RelayServer(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(size)
                hdr = self.headers.get("X-Board-Relay") or ""
                relay_seen.append(hdr)
                code = 200 if hdr.startswith("v1.exp-fleet.") else 403
                out = json.dumps({"ok": code == 200}).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args: object) -> None:
                pass

        srv2 = http.server.HTTPServer(("127.0.0.1", 0), RelayServer)
        port2 = srv2.server_address[1]
        th2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        th2.start()
        try:
            entry2 = {"name": "E-900-b-0", "port": port2, "data_dir": str(data_dir), "use_fixture": False, **me}
            resp2 = exp_fleet.send_http(entry2, "/api/status", {"thread": "T1", "status": "done"})
            self.assertTrue(resp2["ok"])
            self.assertTrue(relay_seen and relay_seen[-1].startswith("v1.exp-fleet."))
        finally:
            srv2.shutdown()
            srv2.server_close()

    def test_concurrent_exp_fleet_up_has_no_port_collisions_or_lost_entries(self) -> None:
        repo = self._fake_repo("conc-repo")
        home = self.tmp / "conc-home"
        fleet_cli = ROOT / "scripts" / "exp_fleet.py"
        specs: list[pathlib.Path] = []
        for idx in range(4):
            sp = self.tmp / f"conc-{idx}.yaml"
            sp.write_text(
                "\n".join([
                    f"id: E-91{idx}",
                    f"title: Concurrent launch test {idx}",
                    "hypothesis: Four concurrent fleet launches preserve every entry without port clashes",
                    "factor: {setting: effort}",
                    "arms:",
                    "  off: {effort: low}",
                    "  on: {effort: high}",
                    "workload: {tasks: synthetic, rev: 1, repeats: 1, task_count: 2}",
                    "case_study: true",
                    "primary: pass rate",
                    "rule: adopt if better",
                    "budget: {usd: 0, window_share: 0.0, gh_calls: 0, boards: 4, hours: 1}",
                ]),
                encoding="utf-8",
            )
            specs.append(sp)

        procs = [
            subprocess.Popen(
                [
                    sys.executable, "-I", str(fleet_cli),
                    "--fleet-home", str(home),
                    "--repo-root", str(repo),
                    "up", str(sp),
                    "--real-gh",
                    "--port-start", "7940",
                    "--port-end", "7979",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for sp in specs
        ]
        try:
            outputs = [p.communicate(timeout=45) for p in procs]
            for i, (proc, (out, err)) in enumerate(zip(procs, outputs, strict=True)):
                self.assertEqual(proc.returncode, 0, f"concurrent up #{i} failed:\nstdout={out}\nstderr={err}")
            reg = exp_fleet.load_registry(home)
            boards = reg["boards"]
            self.assertEqual(len(boards), 8, f"expected 8 registered boards, got {sorted(boards)}")
            ports = [int(b["port"]) for b in boards.values()]
            self.assertEqual(len(set(ports)), 8, f"duplicate ports allocated: {ports}")
            for name, entry in boards.items():
                self.assertTrue(exp_fleet._pid_alive(int(entry["pid"])), f"board {name} not alive")
                self.assertNotIn("reserved", entry)
            self.assertEqual(list(home.glob("fleet.json.*.tmp")), [])
            self.assertTrue((home / "fleet.json.lock").is_file())
        finally:
            exp_fleet.down(home)

    @unittest.skipUnless(os.name == "posix", "distinct POSIX session/process groups")
    def test_fleet_down_calls_stop_all_and_kills_detached_descendants_and_db_pids(self) -> None:
        import sqlite3

        stop_all_marker = self.tmp / "stop_all_called.json"
        runner_pid_file = self.tmp / "runner.pid"
        grandchild_pid_file = self.tmp / "grandchild.pid"
        repo = self.tmp / "orphan-repo"
        repo.mkdir()
        runner_script = repo / "fake_runner.py"
        runner_script.write_text(
            "import pathlib, subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)\n"
            f"pathlib.Path({str(grandchild_pid_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
            "time.sleep(120)\n",
            encoding="utf-8",
        )
        (repo / "server.py").write_text(
            "import http.server, json, os, pathlib, subprocess, sys\n"
            "TOKEN = 'exp-secret-tok'\n"
            "PORT = int(os.environ['BOARD_PORT'])\n"
            f"runner = subprocess.Popen([sys.executable, {str(runner_script)!r}], start_new_session=True)\n"
            f"pathlib.Path({str(runner_pid_file)!r}).write_text(str(runner.pid), encoding='utf-8')\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path == '/api/health':\n"
            "            body = json.dumps({'ok': True, 'running': 'fake'}).encode()\n"
            "            self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers()\n"
            "            self.wfile.write(body)\n"
            "            return\n"
            "        self.send_response(303)\n"
            "        self.send_header('Set-Cookie', f'board_session_{PORT}={TOKEN}; HttpOnly; SameSite=Strict; Path=/')\n"
            "        self.send_header('Location', '/')\n"
            "        self.send_header('Content-Length', '0')\n"
            "        self.end_headers()\n"
            "    def do_POST(self):\n"
            "        size = int(self.headers.get('Content-Length') or 0)\n"
            "        raw = self.rfile.read(size).decode('utf-8')\n"
            "        cookie = self.headers.get('Cookie') or ''\n"
            "        origin = self.headers.get('Origin') or ''\n"
            "        if f'board_session_{PORT}={TOKEN}' not in cookie or origin != f'http://127.0.0.1:{PORT}':\n"
            "            out = b'{\"error\":\"forbidden\"}'\n"
            "            self.send_response(403); self.send_header('Content-Length', str(len(out))); self.end_headers()\n"
            "            self.wfile.write(out); return\n"
            f"        pathlib.Path({str(stop_all_marker)!r}).write_text(json.dumps({{'path': self.path, 'body': json.loads(raw)}}), encoding='utf-8')\n"
            "        out = b'{\"ok\": true, \"stopped\": [\"T1\"]}'\n"
            "        self.send_response(200); self.send_header('Content-Length', str(len(out))); self.end_headers()\n"
            "        self.wfile.write(out)\n"
            "    def log_message(self, *a): pass\n"
            "http.server.HTTPServer(('127.0.0.1', PORT), H).serve_forever()\n",
            encoding="utf-8",
        )

        home = self.tmp / "orphan-home"
        boards = exp_fleet.up(
            exp_id="E-920", arms={"a": {}}, fleet_home=home, repo_root=repo, use_fake_gh=False,
            port_start=7980, port_end=7989,
        )
        server_pid = int(boards[0]["pid"])
        data_dir = pathlib.Path(boards[0]["data_dir"])
        # Spawn an independent detached orphan process and record its PID in the arm's board.db.
        db_orphan = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while (not runner_pid_file.is_file() or not grandchild_pid_file.is_file()) and time.monotonic() < deadline:
                time.sleep(0.05)
            runner_pid = int(runner_pid_file.read_text(encoding="utf-8"))
            grandchild_pid = int(grandchild_pid_file.read_text(encoding="utf-8"))
            self.assertNotEqual(os.getpgid(runner_pid), os.getpgid(server_pid))
            self.assertNotEqual(os.getpgid(grandchild_pid), os.getpgid(server_pid))

            db_path = data_dir / "board.db"
            con = sqlite3.connect(str(db_path))
            try:
                con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, body_json TEXT NOT NULL)")
                ident = exp_fleet._pid_identity(db_orphan.pid)
                body = {"pid": db_orphan.pid, "run": "running"}
                if ident:
                    body["pidStarted"] = int(ident)
                con.execute("INSERT INTO threads (id, body_json) VALUES (?, ?)", ("T9", json.dumps(body)))
                con.commit()
            finally:
                con.close()

            exp_fleet.down(home, exp_id="E-920")

            self.assertTrue(stop_all_marker.is_file(), "down did not call authenticated POST /api/stop-all")
            recorded = json.loads(stop_all_marker.read_text(encoding="utf-8"))
            self.assertEqual(recorded["path"], "/api/stop-all")
            self.assertEqual(recorded["body"], {"force": True})

            end = time.monotonic() + 10.0
            pids = (server_pid, runner_pid, grandchild_pid, db_orphan.pid)
            while any(exp_fleet._pid_alive(p) for p in pids) and time.monotonic() < end:
                db_orphan.poll()
                time.sleep(0.05)
            db_orphan.poll()
            for label, p in zip(("server", "runner", "grandchild", "db_orphan"), pids, strict=True):
                self.assertFalse(exp_fleet._pid_alive(p), f"{label} pid {p} survived exp_fleet.down")
        finally:
            if db_orphan.poll() is None:
                db_orphan.kill()
                db_orphan.wait(timeout=5)

    def test_db_pids_and_server_need_a_verified_start_time_also_on_windows(self) -> None:
        from board import db as board_db

        data_dir = self.tmp / "verify-data"
        data_dir.mkdir()
        store = board_db.SqliteBoardStore(data_dir / "board.db")
        store.write_state({"threads": {
            "T1": {"pid": 4101, "pidStarted": 111},   # start time matches below: ours
            "T2": {"pid": 4102, "pidStarted": 222},   # recycled: the live 4102 started at another time
            "T3": {"pid": 4103},                      # no recorded start time: unverifiable
            "T4": {"pid": 4104, "pidStarted": 444},   # start time unreadable now (protected process)
        }, "messages": [], "permissions": []})
        live_started = {4101: 111, 4102: 999, 4103: 333, 4104: None}
        entry = {"name": "E-950-a-0", "data_dir": str(data_dir), "pid": 4101, "identity": "111"}
        for platform in ("linux", "win32"):
            with self.subTest(platform=platform), \
                    mock.patch.object(exp_fleet.sys, "platform", platform), \
                    mock.patch.object(exp_fleet.peers, "started", side_effect=lambda p: live_started.get(p)), \
                    mock.patch.object(exp_fleet, "_pid_alive", return_value=True):
                self.assertEqual(exp_fleet._db_live_pids(entry), [4101])
                self.assertTrue(exp_fleet._same_process(entry))
                self.assertFalse(exp_fleet._same_process({**entry, "identity": ""}))       # unrecorded: fail closed
                self.assertFalse(exp_fleet._same_process({**entry, "pid": 4102, "identity": "222"}))  # recycled
        # On Windows a recycled server pid and recycled database pids are never handed to taskkill.
        recycled = {"name": "E-950-a-0", "data_dir": str(data_dir), "pid": 4102, "identity": "222", "port": 0}
        with mock.patch.object(exp_fleet.sys, "platform", "win32"), \
                mock.patch.object(exp_fleet.peers, "started", side_effect=lambda p: live_started.get(p)), \
                mock.patch.object(exp_fleet, "_pid_alive", return_value=True), \
                mock.patch.object(exp_fleet.subprocess, "run") as run:
            exp_fleet._stop_entry(recycled)
        run.assert_not_called()
        # Dead server: only the verified database pid reaches taskkill.
        dead_server = {**recycled, "pid": 4999}
        with mock.patch.object(exp_fleet.sys, "platform", "win32"), \
                mock.patch.object(exp_fleet.peers, "started", side_effect=lambda p: live_started.get(p)), \
                mock.patch.object(exp_fleet, "_pid_alive", side_effect=lambda p: p != 4999), \
                mock.patch.object(exp_fleet.subprocess, "run") as run:
            exp_fleet._stop_entry(dead_server)
        self.assertEqual([c.args[0] for c in run.call_args_list], [["taskkill", "/PID", "4101", "/T", "/F"]])

    def test_fixture_arm_settings_and_inherited_fixture_command_cannot_reach_a_real_engine(self) -> None:
        base = self._small_spec(2)
        calls = {"probe": 0, "exec": 0}

        def probe(_a: str, _c: dict, _e: Turn1Expectation) -> Turn1Receipt:
            calls["probe"] += 1
            return Turn1Receipt(ok=True, terminal_seen=True)

        def executor(_t: dict, _a: str, _c: dict) -> dict:
            calls["exec"] += 1
            return {"passed": True, "cost_usd": 0.0}

        def run(spec, *, fixture_only: bool | None = False):
            return runner.run_paired_tasks(
                spec, [{"id": "t0"}, {"id": "t1"}], executor=executor, probe=probe,
                ledger_path=self.ledger, evidence_dir=self.evidence, fixture_only=fixture_only,
            )

        arms = list(base.arms.items())
        (a0, c0), (a1, c1) = arms[0], arms[1]
        conflicting = dataclasses.replace(base, budget={**base.budget, "usd": 5.0}, arms={
            a0: {**c0, "fixture_agent": {"enabled": True}, "engine": "claude"},
            a1: {**c1, "fixture_agent": {"enabled": True}, "engine": "claude"}})
        res = run(conflicting)
        self.assertEqual(res.verdict, "invalid")
        self.assertIn("engine 'claude'", res.reason)
        override = dataclasses.replace(base, budget={**base.budget, "usd": 5.0}, arms={
            a0: {**c0, "fixture_agent": {"enabled": True, "cmd": "/usr/bin/real-agent"}},
            a1: {**c1, "fixture_agent": {"enabled": True, "cmd": "/usr/bin/real-agent"}}})
        self.assertIn("command override", run(override).reason)
        workload = dataclasses.replace(base, budget={**base.budget, "usd": 5.0},
                                       workload={**base.workload, "engine": "claude"},
                                       arms={a0: {**c0, "engine": "fixture-agent"}, a1: {**c1, "engine": "fixture-agent"}})
        self.assertIn("workload of a fixture arm", run(workload).reason)
        with mock.patch.dict(os.environ, {"BOARD_FIXTURE_AGENT_CMD": "/usr/bin/real-agent"}):
            self.assertIn("BOARD_FIXTURE_AGENT_CMD", run(base, fixture_only=True).reason)
        self.assertEqual(calls, {"probe": 0, "exec": 0})
        # The fleet never hands an inherited fixture command override to a fixture board.
        env = exp_fleet._build_env(
            name="E-951-a-0", exp_id="E-951", arm="a", port=7950, data_dir=self.tmp / "d",
            settings_file=self.tmp / "s.json", policy_file=self.tmp / "p.json", authority_file=self.tmp / "a.md",
            use_fixture=True, fake_gh_env={}, arm_cfg={},
            base_env={"BOARD_FIXTURE_AGENT_CMD": "/usr/bin/real-agent", "PATH": "/bin"},
        )
        self.assertNotIn("BOARD_FIXTURE_AGENT_CMD", env)

    def test_send_http_refuses_reserved_stale_unverified_and_unauthenticated_boards(self) -> None:
        me = {"pid": os.getpid(), "identity": exp_fleet._pid_identity(os.getpid())}
        self.assertTrue(me["identity"] or os.name == "nt" or not sys.platform.startswith("linux"))
        cases = {
            "reserved": {"name": "E-952-a-0", "port": 7952, "reserved": True, "reserved_pid": os.getpid(), "pid": 0},
            "no launched process": {"name": "E-952-a-0", "port": 7952, "pid": 0},
            "not running": {"name": "E-952-a-0", "port": 7952, "pid": 2 ** 22 + 12345, "identity": "1"},
            "not the process": {"name": "E-952-a-0", "port": 7952, "pid": os.getpid(), "identity": "1"},
        }
        for word, entry in cases.items():
            with self.subTest(word), self.assertRaises(exp_fleet.ExpFleetError) as cm:
                exp_fleet.send_http(entry, "/api/stop-all", {"force": True})
            self.assertIn(word, str(cm.exception))
        # A verified board that hands out no cookie and has no relay key: refuse instead of sending unauthenticated.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            free_port = sock.getsockname()[1]
        with self.assertRaises(exp_fleet.ExpFleetError) as cm:
            exp_fleet.send_http({"name": "E-952-a-0", "port": free_port, **me}, "/api/stop-all", {"force": True})
        self.assertIn("no session cookie or relay key", str(cm.exception))

    def test_arm_names_must_be_safe_directory_names_and_removal_stays_in_the_fleet_home(self) -> None:
        home = self.tmp / "names-home"
        for bad in ("../escape", "a/b", "..", ".hidden", "a\\b", ""):
            with self.subTest(arm=bad), self.assertRaises(exp_fleet.ExpFleetError):
                exp_fleet.up(exp_id="E-953", arms={bad: {}}, fleet_home=home, repo_root=self.tmp, wait_ready=False)
        with self.assertRaises(exp_fleet.ExpFleetError):
            exp_fleet.up(exp_id="../E-953", arms={"a": {}}, fleet_home=home, repo_root=self.tmp, wait_ready=False)
        self.assertFalse((self.tmp / "escape-0").exists())
        spec = self._small_spec(12)
        _arm0, cfg0 = next(iter(spec.arms.items()))
        bad_spec = dataclasses.replace(spec, arms={**spec.arms, "../x": dict(cfg0)})
        self.assertTrue(any("arm name '../x'" in e for e in validate_spec(bad_spec)))
        # A registry entry naming a worktree outside the fleet home is never removed.
        outside = self.tmp / "outside" / "worktree"
        outside.mkdir(parents=True)
        (outside / "keep.txt").write_text("x", encoding="utf-8")
        home.mkdir(exist_ok=True)
        exp_fleet._remove_worktree(self.tmp, outside, home)
        self.assertTrue((outside / "keep.txt").is_file())
        inside = home / "E-953" / "a-0" / "worktree"
        inside.mkdir(parents=True)
        exp_fleet._remove_worktree(self.tmp, inside, home)
        self.assertFalse(inside.exists())

    def test_cancelled_or_replaced_reservation_is_never_published_or_rolled_back_by_its_old_launch(self) -> None:
        repo = self._fake_repo("resv-repo")
        home = self.tmp / "resv-home"
        name = "E-954-a-0"
        replacement = {"name": name, "port": 7999, "pid": 0, "exp": "E-954", "arm": "a", "reserved": True,
                       "reserved_pid": os.getpid(), "reservation": "other-launch", "started": 1.0}
        real_build_env = exp_fleet._build_env
        started_pids: list[int] = []
        real_popen = exp_fleet.subprocess.Popen

        def replace_slot_then_build(**kw):
            # While this launch starts its board, another launch takes the slot over.
            with exp_fleet._registry_lock(home):
                reg = exp_fleet.load_registry(home)
                reg["boards"][name] = dict(replacement)
                exp_fleet.save_registry(home, reg)
            return real_build_env(**kw)

        def popen(*a, **kw):
            proc = real_popen(*a, **kw)
            started_pids.append(proc.pid)
            return proc

        with mock.patch.object(exp_fleet, "_build_env", side_effect=replace_slot_then_build), \
                mock.patch.object(exp_fleet.subprocess, "Popen", side_effect=popen):
            with self.assertRaises(exp_fleet.ExpFleetError) as cm:
                exp_fleet.up(exp_id="E-954", arms={"a": {}}, fleet_home=home, repo_root=repo,
                             use_fake_gh=False, wait_ready=False, port_start=7960, port_end=7969)
        self.assertIn("no longer reserved by this launch", str(cm.exception))
        # The other launch's slot survives the failed launch's rollback; its own board was stopped.
        self.assertEqual(exp_fleet.load_registry(home)["boards"].get(name), replacement)
        self.assertTrue(started_pids)
        end = time.monotonic() + 10.0
        while any(exp_fleet._pid_alive(p) for p in started_pids) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(any(exp_fleet._pid_alive(p) for p in started_pids))
        # A late rollback by a cancelled launch touches only slots it still owns.
        exp_fleet._rollback(home, [name], "cancelled-launch")
        self.assertEqual(exp_fleet.load_registry(home)["boards"].get(name), replacement)
        exp_fleet._rollback(home, [name], "other-launch")
        self.assertNotIn(name, exp_fleet.load_registry(home)["boards"])

    def test_build_env_scrubs_every_inherited_board_var_but_the_safe_allowlist(self) -> None:
        env = exp_fleet._build_env(
            name="E-955-a-0", exp_id="E-955", arm="a", port=7955, data_dir=self.tmp / "d",
            settings_file=self.tmp / "s.json", policy_file=self.tmp / "p.json", authority_file=self.tmp / "a.md",
            use_fixture=True, fake_gh_env={}, arm_cfg={},
            base_env={"BOARD_PI_GATE": '{"argv":["python"],"rules":{}}', "BOARD_RUN_THREAD": "T42",
                      "BOARD_RUN_ID": "run-1", "BOARD_PORT": "7820", "BOARD_DATA": "/prod/board-data",
                      "BOARD_TEST_WORKERS": "4", "PATH": "/bin"},
        )
        for leaked in ("BOARD_PI_GATE", "BOARD_RUN_THREAD", "BOARD_RUN_ID"):
            self.assertNotIn(leaked, env)
        self.assertEqual(env["BOARD_PORT"], "7955")
        self.assertEqual(env["BOARD_DATA"], str(self.tmp / "d"))
        self.assertEqual(env["BOARD_TEST_WORKERS"], "4")
        self.assertEqual(env["PATH"], "/bin")

    def test_fixture_payload_and_settings_cannot_weaken_a_fixture_board(self) -> None:
        entry = {"name": "E-956-a-0", "port": 7956, "use_fixture": True}
        bad = [
            {"agents": "codex"},
            {"default_where": "cloud"},
            {"continuity": {"enabled": True}},
            {"continuity": True},
            {"fixture_agent": {"enabled": False}},
            {"fixture_agent": "off"},
            {"fixture_agent": {"enabled": True, "cmd": "/usr/bin/real-agent"}},
            {"settings": {"agents": "claude"}},
            {"brief": {"default_where": "vps"}},
        ]
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(exp_fleet.ExpFleetError):
                exp_fleet._check_fixture_payload(entry, payload)
        for ok in ({"agents": "fixture-agent", "default_where": "local", "continuity": {"enabled": False}},
                   {"fixture_agent": {"enabled": True, "decision": "auto"}}, {"title": "t", "engine": "fixture-agent"}):
            exp_fleet._check_fixture_payload(entry, ok)
        # A fixture arm's non-dict fixture_agent becomes an enabled dict, and a command override is dropped.
        for raw in ("off", None, ["x"], {"enabled": False, "cmd": "/usr/bin/real-agent"}):
            with self.subTest(fixture_agent=raw):
                merged = exp_fleet._arm_settings({}, {"fixture_agent": raw}, use_fixture=True)
                self.assertEqual(merged["fixture_agent"]["enabled"], True)
                self.assertNotIn("cmd", merged["fixture_agent"])
                self.assertEqual(merged["agents"], "fixture-agent")

    def test_send_and_down_stay_off_production_ports_and_foreign_data_folders(self) -> None:
        me = {"pid": os.getpid(), "identity": exp_fleet._pid_identity(os.getpid())}
        for port in sorted(exp_fleet.PRODUCTION_PORTS):
            with self.subTest(port=port), self.assertRaises(exp_fleet.ExpFleetError) as cm:
                exp_fleet.send_http({"name": "E-957-a-0", "port": port, **me}, "/api/stop-all", {"force": True})
            self.assertIn("production port", str(cm.exception))
        home = self.tmp / "dd-home"
        inside = home / "E-957" / "a-0" / "data"
        outside = self.tmp / "elsewhere" / "data"
        prod = self.tmp / "board-data"
        for d in (inside, outside, prod):
            (d / "runtime").mkdir(parents=True)
            (d / "runtime" / "relay-key").write_text("b" * 64, encoding="utf-8")
        self.assertEqual(exp_fleet._entry_data_dir({"data_dir": str(inside)}, home), inside)
        self.assertIsNone(exp_fleet._entry_data_dir({"data_dir": str(outside)}, home))
        self.assertIsNone(exp_fleet._entry_data_dir({"data_dir": str(prod)}))
        self.assertEqual(exp_fleet._db_live_pids({"data_dir": str(outside)}, home), [])
        # A relay key in a folder outside the fleet home is never used: no cookie and no usable key fails closed.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            free_port = sock.getsockname()[1]
        with self.assertRaises(exp_fleet.ExpFleetError) as cm:
            exp_fleet.send_http({"name": "E-957-a-0", "port": free_port, "data_dir": str(outside), **me},
                                "/api/stop-all", {"force": True}, fleet_home=home)
        self.assertIn("no session cookie or relay key", str(cm.exception))

    def test_only_verified_or_launched_server_process_groups_are_signalled(self) -> None:
        verified = {100, 300}
        same = verified.__contains__
        alive = {100, 200, 300}
        with mock.patch.object(exp_fleet, "_pid_alive", side_effect=lambda p: p in alive):
            ok = functools.partial(exp_fleet._signalable_group, still_same=same, server_pgid=400, my_pgid=50)
            self.assertTrue(ok(100, {100, 101}))        # leader is a verified target
            self.assertFalse(ok(200, {200, 201}))       # leader alive but unverified (recycled or foreign)
            self.assertFalse(ok(250, {250, 251}))       # leader gone and not the launched server: a stranger's group
            self.assertTrue(ok(400, {401}))             # the launched server's group after the server exited
            self.assertFalse(ok(50, {50}))              # never our own group
            self.assertFalse(ok(1, {1}))
            alive.add(400)
            self.assertFalse(ok(400, {401}))            # server pgid with a live, unverified leader: not ours now

    def test_nonfinite_budget_caps_are_rejected(self) -> None:
        for bad in (float("nan"), float("inf"), float("-inf")):
            for key in ("usd", "window_share", "gh_calls", "boards", "hours"):
                with self.subTest(key=key, value=bad):
                    spec = dataclasses.replace(self._small_spec(12), budget={**self._small_spec(12).budget, key: bad})
                    self.assertTrue(any(f"budget cap {key!r} must be a finite number" in e for e in validate_spec(spec)))
        path = self.tmp / "nan.yaml"
        src = (ROOT / "tests" / "fixtures" / "experiments" / "E-002" / "spec.yaml").read_text(encoding="utf-8")
        path.write_text(re.sub(r"usd: [0-9.]+", "usd: .nan", src, count=1), encoding="utf-8")
        loaded = load_spec(path)
        self.assertTrue(any("must be a finite number" in e for e in validate_spec(loaded)))

    def test_budget_cap_checked_before_canary_probes_and_copies_must_be_at_least_one(self) -> None:
        # 1. Pre-canary budget check prevents probes and tasks when cap is already violated.
        spec = self._small_spec(2, boards=1)  # 2 arms > boards cap 1
        probes = 0
        execs = 0

        def probe(_a: str, _c: dict, _e: Turn1Expectation) -> Turn1Receipt:
            nonlocal probes
            probes += 1
            return Turn1Receipt(ok=True, terminal_seen=True)

        def executor(_t: dict, _a: str, _c: dict) -> dict:
            nonlocal execs
            execs += 1
            return {"passed": True, "cost_usd": 0.0}

        res = runner.run_paired_tasks(
            spec,
            [{"id": "t1"}, {"id": "t2"}],
            executor=executor,
            probe=probe,
            ledger_path=self.ledger,
            evidence_dir=self.evidence,
        )
        self.assertEqual(probes, 0)
        self.assertEqual(execs, 0)
        self.assertEqual(res.verdict, "inconclusive")
        self.assertIn("budget cap hit: boards", res.reason)

        # Also check pre-canary window_share cap.
        spec_ws = self._small_spec(2, window_share=0.10)
        res_ws = runner.run_paired_tasks(
            spec_ws,
            [{"id": "t1"}],
            executor=executor,
            probe=probe,
            ledger_path=self.ledger,
            evidence_dir=self.evidence,
            window_share_fn=lambda: 0.25,
        )
        self.assertEqual(probes, 0)
        self.assertEqual(execs, 0)
        self.assertIn("budget cap hit: window_share", res_ws.reason)

        # 2. --copies <= 0 rejected with clear error in CLI and Python API.
        with self.assertRaises(exp_fleet.ExpFleetError) as cm:
            exp_fleet.up(exp_id="E-930", arms={"a": {}}, fleet_home=self.tmp / "c0", repo_root=ROOT, copies=0)
        self.assertIn("copies must be >= 1", str(cm.exception))

        fleet_cli = ROOT / "scripts" / "exp_fleet.py"
        spec_path = ROOT / "tests" / "fixtures" / "experiments" / "E-002" / "spec.yaml"
        for bad_copies in ("0", "-2"):
            proc = subprocess.run(
                [sys.executable, "-I", str(fleet_cli), "--fleet-home", str(self.tmp / "c-cli"), "up", str(spec_path), "--copies", bad_copies],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("copies must be >= 1", proc.stderr)

    def test_live_fixture_board_send_http_auth_and_blocks_claude_engine(self) -> None:
        import http.client

        home = self.tmp / "live-fx-home"
        fleet_cli = ROOT / "scripts" / "exp_fleet.py"
        boards = exp_fleet.up(
            exp_id="E-940",
            arms={"off": {"compaction": {"mode": "off"}}},
            fleet_home=home,
            repo_root=ROOT,
            use_fixture=True,
            use_fake_gh=True,
            port_start=7990,
            port_end=7999,
        )
        try:
            entry = boards[0]
            self.assertEqual(entry["name"], "E-940-off-0")
            # Authenticated CLI `exp_fleet.py send` succeeds on cookie-protected /api/stop-all (no HTTP 403).
            proc = subprocess.run(
                [
                    sys.executable, "-I", str(fleet_cli),
                    "--fleet-home", str(home),
                    "send", entry["name"], "/api/stop-all", '{"force": true}',
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            body = json.loads(proc.stdout)
            self.assertTrue(body.get("ok"), body)

            # Even bypassing send_http(), the launched fixture board itself rejects engine="claude" with HTTP 400.
            port = int(entry["port"])
            cookie = exp_fleet._acquire_session_cookie(port)
            self.assertTrue(cookie.startswith(f"board_session_{port}="), cookie)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            try:
                payload = json.dumps({
                    "title": "Blocked claude brief",
                    "first_message": "Try running claude on a fixture arm",
                    "engine": "claude",
                    "size": "tiny",
                    "cloud": False,
                }).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/threads/new",
                    body=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Cookie": cookie,
                    },
                )
                resp = conn.getresponse()
                raw = resp.read(65536).decode("utf-8", errors="replace")
                self.assertEqual(resp.status, 400, f"expected fixture board to reject engine=claude, got {resp.status}: {raw}")
                self.assertIn("claude", raw.lower())
            finally:
                conn.close()
        finally:
            exp_fleet.down(home, exp_id="E-940")


if __name__ == "__main__":
    unittest.main()
