"""Tests for configurable boundary & pre-idle auto-compaction, engine knobs, and E-004 telemetry.

Run:  python -I tests\\test_compaction.py
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-compaction-test-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
os.environ["BOARD_DOTENV"] = "0"
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import agents, compaction, config, engines, peers, runs, runsettings, store, usage
from board.engines.base import RunContext

assert config.DATA == TMP, "tests must never touch the real data folder"


class ConfigAndMathTests(unittest.TestCase):
    def test_default_settings_are_safe_off(self):
        cfg = compaction.settings(raw_settings={})
        self.assertEqual(cfg.mode, "off")
        self.assertFalse(cfg.enabled)
        self.assertFalse(cfg.boundary_enabled)
        self.assertFalse(cfg.pre_idle_enabled)
        self.assertEqual(cfg.boundary_threshold_tokens, 275_000)
        self.assertEqual(cfg.pre_idle_threshold_tokens, 200_000)
        self.assertEqual(cfg.cache_ttl_s, 3600)
        self.assertEqual(cfg.pre_idle_lead_s, 600)
        self.assertFalse(cfg.pre_idle_after_expiry)
        self.assertEqual(cfg.claude_auto_compact_window, 0)
        self.assertEqual(cfg.codex_post_turn_compact_pct, 0)

    def test_per_thread_override_precedence_for_e004(self):
        t = {
            "id": "T10",
            "compaction": {
                "mode": "pre_idle",
                "pre_idle_threshold_tokens": 180_000,
                "experiment_arm": "E-004:pre_idle",
            },
        }
        cfg = compaction.settings(t, raw_settings={"mode": "boundary", "experiment_arm": "E-004:boundary"})
        self.assertEqual(cfg.mode, "pre_idle")
        self.assertTrue(cfg.pre_idle_enabled)
        self.assertFalse(cfg.boundary_enabled)
        self.assertEqual(cfg.pre_idle_threshold_tokens, 180_000)
        self.assertEqual(cfg.experiment_arm, "E-004:pre_idle")

    def test_env_override_and_clamping(self):
        with mock.patch.dict(os.environ, {"BOARD_COMPACTION_MODE": "both"}):
            cfg = compaction.settings(raw_settings=None)
            self.assertEqual(cfg.mode, "both")
            self.assertTrue(cfg.boundary_enabled)
            self.assertTrue(cfg.pre_idle_enabled)

        clamped = compaction.settings(raw_settings={
            "mode": "invalid-mode",
            "boundary_threshold_tokens": 5000,
            "claude_auto_compact_window": 200,
            "codex_post_turn_compact_pct": 150,
        })
        self.assertEqual(clamped.mode, "off")
        self.assertEqual(clamped.boundary_threshold_tokens, compaction.MIN_THRESHOLD_TOKENS)
        self.assertEqual(clamped.claude_auto_compact_window, compaction.MIN_CLAUDE_AUTO_COMPACT_WINDOW)
        self.assertEqual(clamped.codex_post_turn_compact_pct, 100)

    def test_break_even_calls_matches_design_math(self):
        # 1h TTL at 400k -> ~7.78 calls, 800k -> ~4.21 calls, 200k -> ~16.25 calls
        n400_1h = compaction.break_even_calls(400_000, cache_ttl="1h")
        n800_1h = compaction.break_even_calls(800_000, cache_ttl="1h")
        n200_1h = compaction.break_even_calls(200_000, cache_ttl="1h")
        n400_5m = compaction.break_even_calls(400_000, cache_ttl="5m")
        self.assertAlmostEqual(n400_1h, 7.7778, places=3)
        self.assertAlmostEqual(n800_1h, 4.2105, places=3)
        self.assertAlmostEqual(n200_1h, 16.25, places=2)
        self.assertLess(n400_5m, n400_1h)
        # Rework overhead increases break-even calls
        n400_rework = compaction.break_even_calls(400_000, cache_ttl="1h", rework_overhead=0.15)
        self.assertGreater(n400_rework, n400_1h)
        # Context <= post_tokens never breaks even
        self.assertEqual(compaction.break_even_calls(30_000, post_tokens=40_000), float("inf"))


class PolicyDecisionTests(unittest.TestCase):
    def _thread(self, **extra):
        base = {
            "id": "T1",
            "engine": "claude",
            "ccid": "sess-1",
            "status": "need",
            "run": "idle",
            "lastContextTokens": 300_000,
            "lastRunEndedAt": 1000.0,
        }
        base.update(extra)
        return base

    def test_boundary_decision_rules(self):
        cfg_off = compaction.settings(raw_settings={"mode": "off"})
        cfg_b = compaction.settings(raw_settings={"mode": "boundary", "boundary_threshold_tokens": 275_000, "cooldown_s": 1800})
        t = self._thread()

        self.assertEqual(
            compaction.should_compact_boundary("T1", t, context_tokens=300_000, now_s=2000.0, has_queued=False, cfg=cfg_off)[0],
            False,
        )
        ok, why = compaction.should_compact_boundary("T1", t, context_tokens=300_000, now_s=2000.0, has_queued=False, cfg=cfg_b)
        self.assertTrue(ok)
        self.assertIn("boundary:", why)

        # Below threshold
        ok_low, why_low = compaction.should_compact_boundary("T1", t, context_tokens=200_000, now_s=2000.0, has_queued=False, cfg=cfg_b)
        self.assertFalse(ok_low)
        self.assertIn("below_threshold", why_low)

        # Follow-up queued blocks boundary compaction
        ok_q, why_q = compaction.should_compact_boundary("T1", t, context_tokens=300_000, now_s=2000.0, has_queued=True, cfg=cfg_b)
        self.assertFalse(ok_q)
        self.assertEqual(why_q, "followup_queued")

        # Done, cloud, review, probe, ORCH (default) are excluded
        self.assertFalse(compaction.should_compact_boundary("T1", self._thread(status="done"), context_tokens=400_000, now_s=2000.0, has_queued=False, cfg=cfg_b)[0])
        self.assertFalse(compaction.should_compact_boundary("T1", self._thread(cloud=True), context_tokens=400_000, now_s=2000.0, has_queued=False, cfg=cfg_b)[0])
        self.assertFalse(compaction.should_compact_boundary("T1", self._thread(kind="review"), context_tokens=400_000, now_s=2000.0, has_queued=False, cfg=cfg_b)[0])
        self.assertFalse(compaction.should_compact_boundary("ORCH", self._thread(), context_tokens=400_000, now_s=2000.0, has_queued=False, cfg=cfg_b)[0])

        # Cooldown respected
        ok_cd, why_cd = compaction.should_compact_boundary("T1", self._thread(lastCompactedAt=1500.0), context_tokens=400_000, now_s=2000.0, has_queued=False, cfg=cfg_b)
        self.assertFalse(ok_cd)
        self.assertIn("cooldown", why_cd)

        # ORCH opt-in works
        cfg_orch = compaction.settings(raw_settings={"mode": "boundary", "include_orch": True})
        self.assertTrue(compaction.should_compact_boundary("ORCH", self._thread(), context_tokens=300_000, now_s=2000.0, has_queued=False, cfg=cfg_orch)[0])

    def test_pre_idle_warm_window_and_cold_guard(self):
        cfg = compaction.settings(raw_settings={
            "mode": "pre_idle",
            "pre_idle_threshold_tokens": 200_000,
            "cache_ttl_s": 3600,
            "pre_idle_lead_s": 600,
            "pre_idle_after_expiry": False,
        })
        t = self._thread(lastContextTokens=250_000, lastRunEndedAt=1000.0)

        # Too early: idle = 2500s < 3000s
        ok_early, why_early = compaction.should_compact_pre_idle("T1", t, now_s=3500.0, has_queued=False, busy=False, cfg=cfg)
        self.assertFalse(ok_early)
        self.assertIn("not_idle_enough", why_early)

        # Inside warm pre-expiry window: idle = 3100s in [3000, 3600)
        ok_warm, why_warm = compaction.should_compact_pre_idle("T1", t, now_s=4100.0, has_queued=False, busy=False, cfg=cfg)
        self.assertTrue(ok_warm)
        self.assertIn("cache=warm", why_warm)

        # Past cache expiry (idle = 3700s >= 3600s): blocked by default to avoid cold-cache penalty
        ok_cold, why_cold = compaction.should_compact_pre_idle("T1", t, now_s=4700.0, has_queued=False, busy=False, cfg=cfg)
        self.assertFalse(ok_cold)
        self.assertIn("cache_expired", why_cold)

        # Explicitly enabling pre_idle_after_expiry permits cold-cache experiment arm
        cfg_cold = compaction.settings(raw_settings={
            "mode": "pre_idle",
            "pre_idle_threshold_tokens": 200_000,
            "cache_ttl_s": 3600,
            "pre_idle_lead_s": 600,
            "pre_idle_after_expiry": True,
        })
        ok_cold_allowed, why_cold_allowed = compaction.should_compact_pre_idle("T1", t, now_s=4700.0, has_queued=False, busy=False, cfg=cfg_cold)
        self.assertTrue(ok_cold_allowed)
        self.assertIn("cache=cold", why_cold_allowed)

        # Already compacted since last run -> never loops
        t_done_c = self._thread(lastContextTokens=250_000, lastRunEndedAt=1000.0, lastCompactedAt=1500.0)
        ok_again, why_again = compaction.should_compact_pre_idle("T1", t_done_c, now_s=4100.0, has_queued=False, busy=False, cfg=cfg)
        self.assertFalse(ok_again)
        self.assertEqual(why_again, "already_compacted_since_last_run")


class EngineKnobsTests(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        if config.SETTINGS_FILE.exists():
            config.SETTINGS_FILE.unlink()

    def test_claude_knobs_off_vs_enabled(self):
        t_off = {"id": "T1", "cwd": str(TMP), "engine": "claude", "ccid": "", "kind": "probe"}
        self.assertEqual(compaction.claude_env(t_off), {})
        self.assertEqual(compaction.claude_cli_args(t_off), [])

        claude_driver = engines.get(engines.CLAUDE)
        with mock.patch.object(claude_driver, "settings", return_value="{}"), \
                mock.patch.object(agents, "mcp_config", return_value=str(TMP / "mcp.json")), \
                mock.patch.object(agents, "system_file", return_value=str(TMP / "sys.md")):
            plan_off = claude_driver.plan_run(RunContext("T1", t_off, {"id": "m1", "text": "hi"}, "r1", "hi"))
            self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", plan_off.env)
            self.assertNotIn("--autocompact", plan_off.args)

            t_on = dict(t_off, compaction={
                "mode": "boundary",
                "claude_auto_compact_window": 450_000,
                "claude_use_cli_flag": True,
            })
            plan_on = claude_driver.plan_run(RunContext("T1", t_on, {"id": "m2", "text": "hi"}, "r2", "hi"))
            self.assertEqual(plan_on.env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"), "450000")
            self.assertIn("--autocompact", plan_on.args)
            idx = plan_on.args.index("--autocompact")
            self.assertEqual(plan_on.args[idx + 1], "450000")

    def test_codex_knobs_off_vs_enabled(self):
        codex_driver = engines.get(engines.CODEX)
        t_off = {"id": "T2", "cwd": str(TMP), "engine": "codex", "steering": True}
        with mock.patch.object(agents, "find_codex", return_value="codex"):
            args_off = codex_driver.exec_args(t_off, "gpt-6-luna", "-")
            self.assertFalse(any("model_post_turn_compact_threshold_percent" in a for a in args_off))
            cfg_off = codex_driver._config(t_off, "hi", TMP / "run-off")
            self.assertNotIn("config", cfg_off)

            t_on = dict(t_off, compaction={"mode": "boundary", "codex_post_turn_compact_pct": 65})
            args_on = codex_driver.exec_args(t_on, "gpt-6-luna", "-")
            self.assertIn("model_post_turn_compact_threshold_percent=65", args_on)
            cfg_on = codex_driver._config(t_on, "hi", TMP / "run-on")
            self.assertIn("model_post_turn_compact_threshold_percent=65", cfg_on["config"])

            # Compact invocation itself should not inject post-turn compact threshold
            cfg_compact = codex_driver._config(t_on, "", TMP / "run-c", compact=True, compact_prompt="sum")
            self.assertNotIn("config", cfg_compact)


class TokenContextAndTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.ledger = TMP / f"usage-{time.time_ns()}.jsonl"
        self.patch_ledger = mock.patch.object(usage, "LEDGER", self.ledger)
        self.patch_ledger.start()
        self.addCleanup(self.patch_ledger.stop)

    def test_token_count_tracks_last_single_call_context(self):
        tc = usage.TokenCount(fresh=True)
        # First assistant call: 120k context
        tc.see({"type": "assistant", "message": {"usage": {
            "input_tokens": 500, "cache_creation_input_tokens": 19_500, "cache_read_input_tokens": 100_000, "output_tokens": 800,
        }}})
        self.assertEqual(tc.context_tokens(), 120_000)
        # Second assistant call: 285k context
        tc.see({"type": "assistant", "message": {"usage": {
            "input_tokens": 1000, "cache_creation_input_tokens": 4000, "cache_read_input_tokens": 280_000, "output_tokens": 900,
        }}})
        self.assertEqual(tc.context_tokens(), 285_000)

        # Codex singleCall board.usage
        tc_codex = usage.TokenCount(engine="codex")
        tc_codex.see({"type": "board.usage", "engine": "codex", "model": "gpt-6-luna", "singleCall": True,
                      "in": 1200, "cw": 0, "cr": 210_000, "out": 500, "usageEventId": "1"})
        self.assertEqual(tc_codex.context_tokens(), 211_200)

    def test_compaction_ledger_telemetry_and_summary_share(self):
        # Record a normal run + a compaction event in two E-004 arms
        t_b = {"id": "T1", "cwd": str(TMP), "engine": "claude", "compaction": {"mode": "boundary", "experiment_arm": "E-004:boundary"}}
        usage.record_start("T1", "r1", t_b, {"id": "m1"}, engine="claude", model="claude-opus-5-5", effort="high")
        tc_run = usage.TokenCount(fresh=True)
        tc_run.add("claude-opus-5-5", 10_000, 50_000, 40_000, 300_000, 1.26)
        usage.record_end("r1", {"id": "m1", "state": "answered"}, tc_run)

        usage.record_compaction(
            "T1", "r1-compact", engine="claude", model="claude-opus-5-5",
            trigger="boundary", mode="boundary", ok=True, cache_state="warm",
            pre_context_tokens=310_000, post_context_tokens=38_000,
            overhead_tokens={"in": 1000, "cw": 38_000, "out": 8000, "cr": 310_000, "total": 47_000},
            overhead_usd=0.526, reason="boundary:ctx=310000>=275000", experiment_arm="E-004:boundary",
        )

        # load() must NOT confuse ev="compaction" with normal runs
        runs_loaded, _ = usage.load(self.ledger)
        self.assertIn("r1", runs_loaded)
        self.assertNotIn("r1-compact", runs_loaded)
        self.assertEqual(runs_loaded["r1"].get("experimentArm"), "E-004:boundary")

        events = usage.compaction_events(self.ledger)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["trigger"], "boundary")
        self.assertEqual(events[0]["cacheState"], "warm")
        self.assertEqual(events[0]["overheadTokens"]["out"], 8000)

        summary = usage.compaction_summary(self.ledger)
        self.assertEqual(summary["totals"]["compactions"], 1)
        self.assertEqual(summary["totals"]["warm"], 1)
        self.assertAlmostEqual(summary["totals"]["overhead_usd"], 0.526, places=4)
        # run_tokens = 100k, overhead_total = 47k -> share = 47 / 147
        self.assertAlmostEqual(summary["totals"]["compaction_token_share"], 47_000 / 147_000, places=4)
        # run_output = 40k, overhead_out = 8k -> output share = 8 / 48 (comparable to HF Legion's ~23-25%)
        self.assertAlmostEqual(summary["totals"]["compaction_output_share"], 8_000 / 48_000, places=4)
        self.assertEqual(len(summary["by_arm"]), 1)
        self.assertEqual(summary["by_arm"][0]["arm"], "E-004:boundary")


class FakeCompactProc:
    pid = 9191

    def __init__(self, log_path: pathlib.Path, lines: list[dict]):
        self.log_path = log_path
        self.lines = lines
        self.done = threading.Event()
        self.waiting = threading.Event()

    def wait(self, timeout=None):
        self.worker = threading.current_thread()
        self.waiting.set()
        self.done.wait(10)
        self.log_path.write_text("\n".join(json.dumps(x) for x in self.lines) + "\n", encoding="utf-8")
        return 0


class RunsIntegrationTests(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        config.LOGS.mkdir(parents=True, exist_ok=True)
        self.ledger = TMP / f"runs-usage-{time.time_ns()}.jsonl"
        self.spawned: list[tuple[list[str], FakeCompactProc]] = []

        def fake_spawn(args, cwd, log_path, env, prompt=None):
            p = FakeCompactProc(log_path, [
                {"type": "assistant", "message": {"usage": {
                    "input_tokens": 500, "cache_creation_input_tokens": 35_000,
                    "cache_read_input_tokens": 260_000, "output_tokens": 6000,
                }}},
                {"type": "result", "is_error": False, "modelUsage": {
                    "claude-opus-5-5": {
                        "inputTokens": 500, "cacheCreationInputTokens": 35_000,
                        "cacheReadInputTokens": 260_000, "outputTokens": 6000,
                    },
                }, "model_usage_since_last_result": {
                    "claude-opus-5-5": {
                        "inputTokens": 500, "cacheCreationInputTokens": 35_000,
                        "cacheReadInputTokens": 260_000, "outputTokens": 6000,
                    },
                }},
            ])
            self.spawned.append((args, p))
            return p

        patches = [
            mock.patch.object(usage, "LEDGER", self.ledger),
            mock.patch.object(runs, "spawn", side_effect=fake_spawn),
            mock.patch.object(peers, "started", return_value=None),
            mock.patch.object(engines.get(engines.CLAUDE), "settings", return_value="{}"),
        ]
        for pt in patches:
            pt.start()
            self.addCleanup(pt.stop)

    def test_auto_compact_due_runs_pre_idle_and_records_telemetry(self):
        now = 5000.0
        store.state["threads"]["T1"] = {
            "id": "T1", "title": "idle thread", "cwd": str(TMP), "driver": "board",
            "engine": "claude", "ccid": "cc-1", "status": "need", "needs": "", "run": "idle",
            "lastContextTokens": 260_000, "lastRunEndedAt": now - 3100.0,
            "compaction": {"mode": "pre_idle", "pre_idle_threshold_tokens": 200_000, "experiment_arm": "E-004:pre_idle"},
        }
        store.state["threads"]["T2"] = {
            "id": "T2", "title": "control thread", "cwd": str(TMP), "driver": "board",
            "engine": "claude", "ccid": "cc-2", "status": "need", "needs": "", "run": "idle",
            "lastContextTokens": 400_000, "lastRunEndedAt": now - 3100.0,
            "compaction": {"mode": "off", "experiment_arm": "E-004:off"},
        }
        triggered = runs.auto_compact_due(now_s=now)
        self.assertEqual(triggered, ["T1"])
        self.assertEqual(len(self.spawned), 1)
        proc = self.spawned[0][1]
        proc.done.set()
        self.assertTrue(proc.waiting.wait(5))
        proc.worker.join(5)

        t1 = store.state["threads"]["T1"]
        self.assertGreater(t1.get("lastCompactedAt", 0), 0)
        self.assertEqual(t1["compactions"][-1]["trigger"], "pre_idle")
        self.assertEqual(t1["compactions"][-1]["mode"], "pre_idle")

        evs = usage.compaction_events(self.ledger)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["thread"], "T1")
        self.assertEqual(evs[0]["trigger"], "pre_idle")
        self.assertEqual(evs[0]["cacheState"], "warm")
        self.assertEqual(evs[0]["preContextTokens"], 260_000)
        self.assertEqual(evs[0]["experimentArm"], "E-004:pre_idle")
        self.assertEqual(evs[0]["overheadTokens"]["out"], 6000)
        self.assertIsNotNone(evs[0]["overheadUsd"])

        # Re-running auto_compact_due immediately must NOT re-trigger (already compacted + cooldown)
        self.assertEqual(runs.auto_compact_due(now_s=now + 60.0), [])

    def test_legacy_compact_reply_with_only_cumulative_model_usage_records_no_overhead(self):
        now = 5000.0
        store.state["threads"]["T1"] = {
            "id": "T1", "title": "idle thread", "cwd": str(TMP), "driver": "board",
            "engine": "claude", "ccid": "cc-1", "status": "need", "needs": "", "run": "idle",
            "lastContextTokens": 260_000, "lastRunEndedAt": now - 3100.0,
            "compaction": {"mode": "pre_idle", "pre_idle_threshold_tokens": 200_000, "experiment_arm": "E-004:pre_idle"},
        }
        self.assertEqual(runs.auto_compact_due(now_s=now), ["T1"])
        proc = self.spawned[0][1]
        proc.lines = [{"type": "result", "is_error": False, "total_cost_usd": 0.9, "modelUsage": {
            "claude-opus-5-5": {"inputTokens": 20, "cacheCreationInputTokens": 30_000,
                                "cacheReadInputTokens": 250_000, "outputTokens": 4000, "costUSD": 0.9}}}]
        proc.done.set()
        self.assertTrue(proc.waiting.wait(5))
        proc.worker.join(5)
        ev = usage.compaction_events(self.ledger)[0]
        # modelUsage / total_cost_usd of a resumed session are cumulative: not this compaction's own share
        self.assertEqual((ev["overheadTokens"]["out"], ev["overheadTokens"]["cw"], ev["overheadTokens"]["cr"]),
                         (0, 0, 0))
        self.assertIsNone(ev["overheadUsd"])

    def test_compact_reply_with_nested_usage_does_not_take_the_cumulative_cost(self):
        now = 5000.0
        store.state["threads"]["T1"] = {
            "id": "T1", "title": "idle thread", "cwd": str(TMP), "driver": "board",
            "engine": "claude", "ccid": "cc-1", "status": "need", "needs": "", "run": "idle",
            "lastContextTokens": 260_000, "lastRunEndedAt": now - 3100.0,
            "compaction": {"mode": "pre_idle", "pre_idle_threshold_tokens": 200_000},
        }
        self.assertEqual(runs.auto_compact_due(now_s=now), ["T1"])
        proc = self.spawned[0][1]
        proc.lines = [{"type": "result", "is_error": False, "total_cost_usd": 0.9,
                       "usage": {"input_tokens": 10, "output_tokens": 500, "cache_read_input_tokens": 90_000}}]
        proc.done.set()
        self.assertTrue(proc.waiting.wait(5))
        proc.worker.join(5)
        ev = usage.compaction_events(self.ledger)[0]
        self.assertEqual(ev["overheadTokens"]["out"], 500)
        self.assertNotAlmostEqual(ev["overheadUsd"], 0.9, places=4)     # total_cost_usd is session-wide

    def test_engine_auto_overhead_is_not_the_context_read_as_input(self):
        got = runs._engine_auto_overhead({"type": "system", "subtype": "compact_boundary",
                                          "compact_metadata": {"pre_tokens": 150_000}})
        self.assertEqual((got["in"], got["out"], got["total"]), (0, 0, 0))
        got = runs._engine_auto_overhead({"compact_metadata": {"pre_tokens": 150_000, "usage": {
            "input_tokens": 5, "output_tokens": 700, "cache_read_input_tokens": 140_000}}})
        self.assertEqual((got["in"], got["out"], got["cr"], got["total"]), (5, 700, 140_000, 705))

    def test_pending_boundary_compact_runs_on_auto_compact_due_once_deciding_clears(self):
        now = 6000.0
        store.state["threads"]["T3"] = {
            "id": "T3", "title": "boundary thread", "cwd": str(TMP), "driver": "board",
            "engine": "claude", "ccid": "cc-3", "status": "need", "needs": "", "run": "idle",
            "deciding": True,
            "lastContextTokens": 320_000, "lastRunEndedAt": now - 10.0,
            "pendingBoundaryCompact": {"ctx": 320_000, "at": now - 10.0, "reason": "boundary:ctx=320000>=275000"},
            "compaction": {"mode": "boundary", "experiment_arm": "E-004:boundary"},
        }
        # Still deciding -> do not race decisions.decide_next
        self.assertEqual(runs.auto_compact_due(now_s=now), [])
        self.assertIn("pendingBoundaryCompact", store.state["threads"]["T3"])

        # Decision finished -> triggers boundary compaction cleanly
        store.state["threads"]["T3"]["deciding"] = False
        triggered = runs.auto_compact_due(now_s=now + 5.0)
        self.assertEqual(triggered, ["T3"])
        self.assertNotIn("pendingBoundaryCompact", store.state["threads"]["T3"])
        proc = self.spawned[0][1]
        proc.done.set()
        self.assertTrue(proc.waiting.wait(5))
        proc.worker.join(5)
        evs = usage.compaction_events(self.ledger)
        self.assertEqual(evs[0]["trigger"], "boundary")
        self.assertEqual(evs[0]["experimentArm"], "E-004:boundary")


    def _idle_thread(self, tid, now, **extra):
        t = {
            "id": tid, "title": "idle thread", "cwd": str(TMP), "driver": "board",
            "engine": "claude", "ccid": "cc-" + tid, "status": "need", "needs": "", "run": "idle",
            "lastContextTokens": 260_000, "lastRunEndedAt": now - 3100.0,
            "compaction": {"mode": "pre_idle", "pre_idle_threshold_tokens": 200_000, "cooldown_s": 0},
        }
        t.update(extra)
        store.state["threads"][tid] = t
        return t

    def test_failed_compaction_backs_off_and_is_recorded_instead_of_retrying_forever(self):
        now = time.time()
        self._idle_thread("T4", now)
        proc_lines = [{"type": "result", "is_error": True, "modelUsage": {}}]

        def failing(args, cwd, log_path, env, prompt=None):
            p = FakeCompactProc(log_path, proc_lines)
            self.spawned.append((args, p))
            return p

        with mock.patch.object(runs, "spawn", side_effect=failing):
            self.assertEqual(runs.auto_compact_due(now_s=now), ["T4"])
            proc = self.spawned[-1][1]
            proc.done.set()
            self.assertTrue(proc.waiting.wait(5))
            proc.worker.join(5)
            t = store.state["threads"]["T4"]
            self.assertGreater(t.get("lastCompactionAttemptAt", 0), 0)
            self.assertNotIn("lastCompactedAt", t)
            evs = usage.compaction_events(self.ledger)
            self.assertEqual([e["ok"] for e in evs], [False])
            # 15 minutes later, 1 hour later: still no new attempt (cooldown_s is 0, the failure back-off is not)
            self.assertEqual(runs.auto_compact_due(now_s=now + 1), [])
            self.assertEqual(runs.auto_compact_due(now_s=now + 600), [])
            self.assertEqual(len(self.spawned), 1)

    def test_unstartable_compaction_is_recorded_failed_and_backs_off(self):
        now = time.time()
        self._idle_thread("T5", now)
        with mock.patch.object(runs, "spawn", side_effect=OSError("no such program")):
            self.assertEqual(runs.auto_compact_due(now_s=now), ["T5"])
            t = store.state["threads"]["T5"]
            self.assertGreater(t.get("lastCompactionAttemptAt", 0), 0)
            self.assertEqual(t["run"], "idle")
            evs = usage.compaction_events(self.ledger)
            self.assertEqual([(e["ok"], e.get("reason")) for e in evs], [(False, "spawn_failed")])
            self.assertEqual(runs.auto_compact_due(now_s=now + 5), [])
            self.assertEqual(len(usage.compaction_events(self.ledger)), 1)

    def test_stopped_compaction_backs_off_too(self):
        now = time.time()
        self._idle_thread("T6", now)
        self.assertEqual(runs.auto_compact_due(now_s=now), ["T6"])
        with store.lock:
            for m in store.state["messages"]:
                if m["thread"] == "T6":
                    m["state"] = "stopped"
        proc = self.spawned[-1][1]
        proc.done.set()
        self.assertTrue(proc.waiting.wait(5))
        proc.worker.join(5)
        t = store.state["threads"]["T6"]
        self.assertGreater(t.get("lastCompactionAttemptAt", 0), 0)
        self.assertEqual([e["ok"] for e in usage.compaction_events(self.ledger)], [False])
        self.assertEqual(runs.auto_compact_due(now_s=now + 5), [])

    def test_post_compaction_context_is_not_the_pre_compaction_input(self):
        now = time.time()
        self._idle_thread("T7", now)
        self.assertEqual(runs.auto_compact_due(now_s=now), ["T7"])
        proc = self.spawned[-1][1]
        proc.done.set()
        self.assertTrue(proc.waiting.wait(5))
        proc.worker.join(5)
        ev = usage.compaction_events(self.ledger)[0]
        pre_input = 500 + 35_000 + 260_000
        self.assertNotEqual(ev["postContextTokens"], pre_input)
        self.assertEqual(ev["postContextTokens"], 6000)                   # the summary the agent wrote
        self.assertEqual(store.state["threads"]["T7"]["lastContextTokens"], 0)   # next turn measures the real one
        ov = ev["overheadTokens"]
        self.assertEqual(ov["total"], 500 + 35_000 + 6000)
        self.assertEqual(ov["cr"], 260_000)
        self.assertEqual(ov["total_with_cr"], ov["total"] + 260_000)
        totals = usage.compaction_summary(self.ledger)["totals"]["overhead_tokens"]
        self.assertEqual(totals["total_with_cr"], ov["total_with_cr"])

    def test_pending_boundary_compact_survives_a_queued_followup(self):
        now = 7000.0
        store.state["threads"]["T8"] = {
            "id": "T8", "title": "boundary", "cwd": str(TMP), "driver": "board",
            "engine": "claude", "ccid": "cc-8", "status": "need", "needs": "", "run": "idle",
            "lastContextTokens": 320_000, "lastRunEndedAt": now - 10.0,
            "pendingBoundaryCompact": {"ctx": 320_000, "at": now - 10.0, "reason": "boundary"},
            "compaction": {"mode": "boundary"},
        }
        store.state["messages"].append({"id": "q1", "thread": "T8", "state": "queued", "text": "next", "principal": "user"})
        self.assertEqual(runs.auto_compact_due(now_s=now), [])
        self.assertIn("pendingBoundaryCompact", store.state["threads"]["T8"])
        store.state["messages"].clear()
        self.assertEqual(runs.auto_compact_due(now_s=now + 1), ["T8"])
        self.assertNotIn("pendingBoundaryCompact", store.state["threads"]["T8"])
        proc = self.spawned[-1][1]
        proc.done.set()
        self.assertTrue(proc.waiting.wait(5))
        proc.worker.join(5)

    def test_threads_being_started_or_reserved_are_not_compacted(self):
        now = time.time()
        self._idle_thread("T9", now)
        self._idle_thread("T10", now)
        runs._reserved.add("T9")
        runs._starting["T10"] = 1
        self.addCleanup(runs._reserved.discard, "T9")
        self.addCleanup(runs._starting.pop, "T10", None)
        self.assertEqual(runs.auto_compact_due(now_s=now), [])

    def test_mode_off_leaves_an_inherited_auto_compact_window_out_of_the_agents_environment(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "123456"}):
            self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", runs.agent_env())
            t_off = {"id": "T1", "cwd": str(TMP), "engine": "claude", "ccid": "", "kind": "probe"}
            self.assertEqual(compaction.claude_env(t_off), {})
            t_on = dict(t_off, compaction={"mode": "boundary", "claude_auto_compact_window": 300_000})
            self.assertEqual(compaction.claude_env(t_on), {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"})


class EngineAutoCompactionTests(unittest.TestCase):
    """The engine compacts by itself in the middle of a run (compact_boundary): the board books its overhead."""

    def test_engine_auto_compaction_records_non_zero_overhead(self):
        tid, rid = "TA", "abcd0001"
        log = config.LOGS / f"{tid}-{rid}.jsonl"
        config.LOGS.mkdir(parents=True, exist_ok=True)
        store.state.update(threads={}, messages=[], permissions=[])
        store.state["threads"][tid] = {"id": tid, "title": "t", "cwd": str(TMP), "status": "working", "run": "running",
                                       "driver": "board", "runId": rid, "pid": 2 ** 22 + 11, "log": str(log), "options": [],
                                       "engine": "claude"}
        m = {"id": "m-" + tid, "thread": tid, "text": "go", "state": "running", "at": store.now(), "startedAt": store.now()}
        store.state["messages"].append(m)
        lines = [
            {"type": "system", "subtype": "init", "model": "claude-x"},
            {"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "auto", "pre_tokens": 180_000,
                                                                                         "usage": {"input_tokens": 12, "output_tokens": 900, "cache_read_input_tokens": 170_000}}},
            {"type": "result", "is_error": False, "result": "DONE: x\nLEFT: y\nNEEDS YOU: nothing", "session_id": "s1",
             "modelUsage": {"claude-x": {"inputTokens": 10, "outputTokens": 5}}},
        ]
        log.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
        booked = []
        with mock.patch.object(store, "save_and_push"), mock.patch.object(store, "save_soon"), \
                mock.patch.object(store, "log_decision"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"), \
                mock.patch.object(runs.reviewgate, "still_passed", return_value=set()), mock.patch.object(runs, "free_slots"), \
                mock.patch.object(runs.usage, "record_end"), mock.patch.object(runs.usage, "seen"), \
                mock.patch.object(runs.usage, "record_call"), \
                mock.patch.object(runs.usage, "record_compaction", side_effect=lambda *a, **k: booked.append(k)):
            runs._read_run(tid, m, 2 ** 22 + 11, log, runs.RunActivity(), runs.steer.ReplyWatch())
        self.assertEqual(len(booked), 1)
        self.assertEqual(booked[0]["trigger"], "engine_auto")
        self.assertEqual(booked[0]["pre_context_tokens"], 180_000)
        ov = booked[0]["overhead_tokens"]
        self.assertEqual((ov["in"], ov["out"], ov["cr"]), (12, 900, 170_000))     # never the context read as new input
        self.assertEqual(ov["total_with_cr"], ov["total"] + ov["cr"])
        self.assertIsNone(booked[0].get("overhead_usd"))


class RunSettingsTests(unittest.TestCase):
    def setUp(self):
        if config.SETTINGS_FILE.exists():
            config.SETTINGS_FILE.unlink()

    def test_compaction_settings_exposed_and_validated(self):
        cat = {s["key"]: s for s in runsettings.catalog()}
        self.assertIn("compaction.mode", cat)
        self.assertEqual(cat["compaction.mode"]["default"], "off")
        self.assertEqual(cat["compaction.mode"]["options"], ["off", "boundary", "pre_idle", "both"])

        self.assertEqual(runsettings.save("compaction.mode", "pre_idle"), "")
        self.assertEqual(compaction.settings().mode, "pre_idle")
        self.assertNotEqual(runsettings.save("compaction.mode", "aggressive"), "")

        # Claude auto-compact window rejects 1..99999, accepts 0 and >= 100000
        self.assertNotEqual(runsettings.save("compaction.claude_auto_compact_window", 50_000), "")
        self.assertEqual(runsettings.save("compaction.claude_auto_compact_window", 400_000), "")
        self.assertEqual(runsettings.save("compaction.claude_auto_compact_window", 0), "")

        self.assertEqual(runsettings.save("compaction.codex_post_turn_compact_pct", 60), "")
        self.assertNotEqual(runsettings.save("compaction.codex_post_turn_compact_pct", 120), "")
        self.assertEqual(runsettings.save("compaction.mode", reset=True), "")
        self.assertEqual(compaction.settings().mode, "off")


if __name__ == "__main__":
    unittest.main()
