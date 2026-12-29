"""Pure pricing tables/provenance (board/engines/pricing.py) and stream/session usage parsing (board/engines/usage.py):
parity with board/pricing.py and board/usage.py shims, Codex tier/context/unreported provenance semantics, and strict
import isolation (zero board.* imports outside board/engines/ under python -I).
Run:  python -I tests\\test_engine_pricing_usage.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-engine-pricing-usage-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import pricing, usage
from board.engines import pricing as engine_pricing, usage as engine_usage
from board.engines.caps import ANTIGRAVITY, CLAUDE, CODEX, PI

FX = HERE / "tests" / "fixtures" / "usage_streams" / "dec_2026_incident"


class EnginePricing(unittest.TestCase):
    def test_board_pricing_shim_reexports_engine_pricing(self):
        for name in (
            "PRICES", "CLAUDE_PRICES", "ENGINE_DEFAULTS", "FALLBACK_SOURCE", "CODEX_PRICE_VERSION",
            "LEGACY_FALLBACK", "FALLBACK_PRICES", "CODEX_STANDARD", "CODEX_ULTRAFAST_PROMO",
            "ULTRAFAST_PROMO_END", "CODEX_GPT5", "TIERS", "estimate", "usage_usd", "codex_price",
            "estimate_for", "billing_mode", "tag", "price_source", "known_price",
        ):
            self.assertIs(getattr(pricing, name), getattr(engine_pricing, name), name)

    def test_codex_pricing_tiers_long_context_promo_and_fallbacks(self):
        before_promo_end = engine_pricing.ULTRAFAST_PROMO_END - 3600
        after_promo_end = engine_pricing.ULTRAFAST_PROMO_END + 3600
        # Standard, priority (2x), ultrafast promo (3x) vs post-promo (6x), gpt-6.1-sol (6x)
        usd_norm, src_norm = engine_pricing.codex_price("gpt-6.2-sol", "normal", before_promo_end, (1_000_000, 0, 100_000, 0), single_call=True)
        usd_prio, _ = engine_pricing.codex_price("gpt-6.2-sol", "priority", before_promo_end, (1_000_000, 0, 100_000, 0), single_call=True)
        usd_fast_promo, _ = engine_pricing.codex_price("gpt-6.2-sol", "ultrafast", before_promo_end, (1_000_000, 0, 100_000, 0), single_call=True)
        usd_fast_post, _ = engine_pricing.codex_price("gpt-6.2-sol", "ultrafast", after_promo_end, (1_000_000, 0, 100_000, 0), single_call=True)
        usd_61_fast, _ = engine_pricing.codex_price("gpt-6.1-sol", "ultrafast", before_promo_end, (1_000_000, 0, 100_000, 0), single_call=True)
        # 1M fresh * 2.0 + 100k out * 10.0, long-context (>272k): fresh 2x -> 4.0, out 1.5x -> 15.0 => 4.0 + 1.5 = 5.5
        self.assertEqual((src_norm, usd_norm), ("list price", 5.5))
        self.assertAlmostEqual(usd_prio, 11.0)
        self.assertAlmostEqual(usd_fast_promo, 16.5)
        self.assertAlmostEqual(usd_fast_post, 33.0)
        self.assertAlmostEqual(usd_61_fast, 33.0)
        # Short context (<= 272k) uses base rates without long-context multiplier
        usd_short, _ = engine_pricing.codex_price("gpt-6.2-sol", "normal", before_promo_end, (100_000, 0, 10_000, 100_000), single_call=True)
        self.assertAlmostEqual(usd_short, (100_000 * 2.0 + 100_000 * 0.1 + 10_000 * 10.0) / 1e6)
        # Non-single-call or cache write or unknown model stays unpriced (never $0)
        self.assertEqual(engine_pricing.codex_price("gpt-6.2-sol", "normal", before_promo_end, (1000, 0, 100, 0), single_call=False), (None, "unpriced"))
        self.assertEqual(engine_pricing.codex_price("gpt-6.2-sol", "normal", before_promo_end, (1000, 5, 100, 0), single_call=True), (None, "unpriced"))
        self.assertEqual(engine_pricing.codex_price("gpt-private-9", "normal", before_promo_end, (1000, 0, 100, 0), single_call=True), (None, "unpriced"))
        # Empty model and gpt-5.5-codex normal use fallback source
        fb_usd, fb_src = engine_pricing.codex_price("", "normal", before_promo_end, (1_000_000, 0, 0, 0), single_call=False)
        self.assertEqual((fb_usd, fb_src), (1.25, engine_pricing.FALLBACK_SOURCE))
        self.assertEqual(engine_pricing.codex_price("gpt-5.5-codex", "normal", before_promo_end, (1_000_000, 0, 0, 0), single_call=False), (1.25, engine_pricing.FALLBACK_SOURCE))
        # GPT-5 family uses list price at normal tier
        self.assertEqual(engine_pricing.estimate_for(CODEX, "gpt-5-mini", 1_000_000, 0, 0, 0), (0.25, "list price"))
        # Antigravity default fallback and metered/subscription tags
        self.assertEqual(engine_pricing.estimate_for(ANTIGRAVITY, "unknown-model", 1_000_000, 0, 0, 0), (1.25, engine_pricing.FALLBACK_SOURCE))
        self.assertEqual(engine_pricing.billing_mode(True), "metered")
        self.assertEqual(engine_pricing.tag(False)["billing"], "subscription")

    def test_price_source_and_known_price_exclude_fallbacks(self):
        self.assertEqual(engine_pricing.price_source(CODEX, "gpt-6.2-sol", {"usd": 0.5}), engine_pricing.LEGACY_FALLBACK)
        self.assertEqual(engine_pricing.price_source(CODEX, "gpt-5", {"usd": 0.5}), "list price")
        self.assertEqual(engine_pricing.price_source(PI, "openrouter/x", {"usd": 0.5}), "billed estimate")
        self.assertEqual(engine_pricing.price_source(CLAUDE, "claude-opus", {"usd": 0.5}), "API-equivalent estimate")
        self.assertEqual(engine_pricing.price_source(CODEX, "gpt-6.2-sol", {"usd": None}), "unpriced")
        self.assertEqual(engine_pricing.known_price({"list price": 1.25, engine_pricing.FALLBACK_SOURCE: 9.0, engine_pricing.LEGACY_FALLBACK: 4.0}), 1.25)
        self.assertIsNone(engine_pricing.known_price({engine_pricing.FALLBACK_SOURCE: 9.0}))


class EngineUsage(unittest.TestCase):
    def test_board_usage_reexports_pure_helpers(self):
        for name in (
            "UNSET", "CLOUD_EFFORT", "PRICES", "FALLBACK_PRICES", "usage_usd", "_usd_by_model",
            "_use_row", "_reasoning", "TokenCount", "_primary", "_difference", "_session_delta",
            "codex_unreported", "price_source", "price_parts", "known_price", "log_tokens",
            "run_id_of", "missing", "header", "resolve_own_runs",
        ):
            self.assertIs(getattr(usage, name), getattr(engine_usage, name), name)
        self.assertIs(usage._head_facts, engine_usage.head_facts)
        self.assertIs(usage._inspect_codex_log, engine_usage.inspect_codex_log)

    def test_codex_unreported_dedup_and_provenance(self):
        # Native Codex Cloud all-zero placeholder -> unreported with reason
        tc_zero = engine_usage.TokenCount(engine=CODEX, where="cloud")
        tc_zero.see({"type": "turn.completed", "usage": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}})
        zero_fields = tc_zero.fields()
        self.assertEqual(zero_fields, {"usageStatus": "unreported", "usageReason": "cloud zero placeholder"})
        self.assertTrue(engine_usage.codex_unreported(zero_fields))
        self.assertEqual(engine_usage.price_parts({**zero_fields, "engine": CODEX}, None), {})

        # Codex Cloud with no token counters -> unreported
        tc_empty = engine_usage.TokenCount(engine=CODEX, where="cloud")
        self.assertEqual(tc_empty.fields(), {"usageStatus": "unreported", "usageReason": "no token counters"})

        # Deduplication by usageEventId and singleCall pricing provenance
        at = engine_pricing.ULTRAFAST_PROMO_END - 1000
        tc = engine_usage.TokenCount(engine=CODEX, service_tier="priority", at=at)
        ev = {"type": "board.usage", "engine": CODEX, "model": "gpt-6.2-sol", "serviceTier": "priority",
              "in": 1000, "cw": 0, "out": 200, "cr": 5000, "re": 50, "singleCall": True, "usageEventId": "ev-1"}
        tc.see(ev)
        tc.see(ev)  # duplicate event id must be ignored
        got = tc.fields()
        self.assertEqual(got["usageStatus"], "reported")
        self.assertEqual(got["serviceTier"], "priority")
        self.assertEqual((got["tokens"], got["processedTokens"]), (1200, 6200))
        u = got["use"]["gpt-6.2-sol"]
        self.assertEqual((u["priceSource"], u["priceVersion"], u["priceModel"]),
                         ("list price", engine_pricing.CODEX_PRICE_VERSION, "gpt-6.2-sol"))
        self.assertEqual(u["usd"], round(2 * (1000 * 2.0 + 5000 * 0.1 + 200 * 10.0) / 1e6, 6))

    def test_pure_facts_of_and_reported_readers_work_without_board_state(self):
        self.assertEqual(
            engine_usage.facts_of(["/custom/bin/my-claude", "-p", "--model", "claude-opus-5-5", "--effort", "high"],
                                  claude_exe="/custom/bin/my-claude"),
            {"engine": CLAUDE, "model": "claude-opus-5-5", "effort": "high"},
        )
        self.assertEqual(
            engine_usage.facts_of(["agy", "--model", "gemini-4-hydrogen-low"]),
            {"engine": ANTIGRAVITY, "model": "gemini-4-hydrogen-low", "effort": "low"},
        )
        self.assertEqual(
            engine_usage.facts_of(["codex", "exec", "-m", "gpt-6.2-sol", "-c", "model_reasoning_effort=high",
                                   "-c", "service_tier=priority", "-"]),
            {"engine": CODEX, "model": "gpt-6.2-sol", "effort": "high", "serviceTier": "priority"},
        )
        self.assertEqual(engine_usage.agy_reported("missing"), {})
        self.assertEqual(engine_usage.codex_reported("missing"), {})

    def test_captured_fixture_logs_parse_identically_through_engines_and_board(self):
        for log in sorted((FX / "logs").glob("*.jsonl")):
            with self.subTest(log=log.name):
                self.assertEqual(engine_usage.log_tokens(log, at=1_798_000_000.0), usage.log_tokens(log, at=1_798_000_000.0))
                self.assertEqual(engine_usage.head_facts(log), usage._head_facts(log))
                self.assertEqual(engine_usage.inspect_codex_log(log), usage._inspect_codex_log(log))


class ImportIsolation(unittest.TestCase):
    def test_engines_pricing_and_usage_import_nothing_outside_engines(self):
        for mod in ("board.engines.pricing", "board.engines.usage"):
            with self.subTest(module=mod):
                code = (f"import sys; sys.path.insert(0, sys.argv[1]); import {mod}; "
                        "print(sorted(m for m in sys.modules if m.startswith('board') "
                        "and not m.startswith('board.engines') and m != 'board'))")
                out = subprocess.run([sys.executable, "-I", "-c", code, str(HERE)],
                                     capture_output=True, text=True, timeout=60, check=True)
                self.assertEqual(out.stdout.strip(), "[]", out.stderr)


if __name__ == "__main__":
    unittest.main()
