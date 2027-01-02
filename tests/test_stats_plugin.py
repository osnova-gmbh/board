"""The core-shipped stats plugin: strictly lazy, typed metric service, Morning Report tab, and no warm-up at start."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent


def run_py(code: str, data: pathlib.Path) -> str:
    env = {**os.environ, "BOARD_DATA": str(data), "BOARD_SETTINGS": str(data / "settings.json"), "BOARD_DOTENV": "0"}
    out = subprocess.run([sys.executable, "-I", "-c", textwrap.dedent(code)], cwd=HERE, env=env, capture_output=True,
                         text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


class StatsPluginLazy(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = pathlib.Path(self.tmp.name) / "data"
        self.data.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_server_import_and_host_start_leave_stats_unloaded(self) -> None:
        loaded = json.loads(run_py("""
            import json, sys
            sys.path.insert(0, ".")
            import server
            from board import plugins
            plugins.ensure_builtins_registered()
            server.app.record_startup_release()
            modules = ("board.plugins.builtin.stats_plugin", "board.stats", "board.statscache",
                       "board.periods", "board.scorecard")
            print(json.dumps([name for name in modules if name in sys.modules]))
        """, self.data))
        self.assertEqual(loaded, [])

    def test_register_start_tick_card_load_no_stats_modules(self) -> None:
        got = json.loads(run_py("""
            import sys, json
            sys.path.insert(0, ".")
            from board import plugins
            reg = plugins.PluginRegistry()
            ids = plugins.ensure_builtins_registered(reg)
            p = reg.get("stats")
            ctx = plugins.PluginContext("stats")
            p.start(ctx); p.tick(ctx, 1.0); p.status(ctx); card = p.card(ctx)
            heavy = [m for m in ("board.plugins.builtin.stats_plugin", "board.stats", "board.statscache", "board.scorecard", "board.usage") if m in sys.modules]
            print(json.dumps({"ids": ids, "heavy": heavy, "headline": card["headline"], "tier": p.manifest.tier,
                              "slots": list(p.manifest.ui_slots)}))
        """, self.data))
        self.assertIn("stats", got["ids"])
        self.assertEqual(got["heavy"], [])
        self.assertEqual(got["headline"], "not loaded yet")
        self.assertEqual((got["tier"], got["slots"]), ("core", ["tab:morning-report"]))

    def test_no_warm_up_thread_or_function_at_start(self) -> None:
        src = (HERE / "board" / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("warm_stats", src)
        self.assertNotIn("warm-stats", src)
        self.assertNotIn("warm_stats", (HERE / "board" / "web.py").read_text(encoding="utf-8"))

    def test_metric_service_is_typed_and_never_blocks(self) -> None:
        got = json.loads(run_py("""
            import sys, json, time
            sys.path.insert(0, ".")
            from board import plugins, statscache
            reg = plugins.PluginRegistry()
            plugins.ensure_builtins_registered(reg)
            p = reg.get("stats"); ctx = plugins.PluginContext("stats")
            t0 = time.monotonic()
            first = p.handle_action(ctx, "metrics", {"period": "day"})
            fast = time.monotonic() - t0
            for _ in range(200):
                if statscache.current() is not None: break
                time.sleep(0.1)
            second = p.handle_action(ctx, "metrics", {"period": "week", "filters": {"engine": ["claude"]}})
            tab = p.handle_action(ctx, "morning_report_tab", {})
            try:
                p.handle_action(ctx, "metrics", {"period": "decade"}); bad = False
            except ValueError:
                bad = True
            print(json.dumps({"fast": fast, "first": sorted(first), "ready2": second["ready"], "period2": second["period"],
                              "tab": sorted(tab), "report": tab["report"], "bad": bad}))
        """, self.data))
        self.assertLess(got["fast"], 2.0)
        self.assertEqual(got["first"], sorted(["ready", "period", "stale", "builtAt", "metrics", "scorecard", "progress"]))
        self.assertTrue(got["ready2"])
        self.assertEqual(got["period2"], "week")
        self.assertEqual(got["tab"], ["metrics", "report", "tab"])
        self.assertIsNone(got["report"])          # the tab never makes a report (no GitHub calls)
        self.assertTrue(got["bad"])

    def test_metrics_feedback_loop_not_wired(self) -> None:
        src = (HERE / "board" / "plugins" / "builtin" / "stats_plugin.py").read_text(encoding="utf-8")
        self.assertNotIn("metrics_feedback", src)
        self.assertNotIn("metrics_feedback", (HERE / "board" / "plugins" / "host.py").read_text(encoding="utf-8"))

    def test_concurrent_reads_are_safe(self) -> None:
        got = run_py("""
            import sys, threading
            sys.path.insert(0, ".")
            from board.plugins.builtin.stats_plugin import SERVICE
            errs = []
            def go():
                try:
                    for _ in range(5): SERVICE.snapshot("week")
                except Exception as e: errs.append(repr(e))
            ts = [threading.Thread(target=go) for _ in range(8)]
            [t.start() for t in ts]; [t.join() for t in ts]
            print("ok" if not errs else errs)
        """, self.data)
        self.assertEqual(got, "ok")


if __name__ == "__main__":
    unittest.main()
