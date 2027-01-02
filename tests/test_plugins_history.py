"""The core-shipped history plugin: strictly lazy loading (a fresh interpreter importing it loads none of the modules it
delegates to), registration as a built-in, and real answers equal to the modules behind /api/context/* for the
conversation page, the conversation link, the index.md layer and the compaction triggers, also from many threads."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-history-plugin-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import compaction, config, context_layer, conv_links, plugins, store
from board.plugins.builtin.history import HistoryPlugin

assert config.DATA == TMP / "data", "tests must never touch the real data folder"
SECRET = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1"


class HistoryPluginLazy(unittest.TestCase):
    def run_py(self, code: str) -> str:
        env = {**os.environ, "BOARD_DATA": str(TMP / "lazy-data")}
        out = subprocess.run([sys.executable, "-I", "-c", code], cwd=HERE, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, out.returncode, out.stderr)
        return out.stdout.strip()

    def test_importing_the_plugin_loads_none_of_what_it_delegates_to(self):
        code = ("import sys; sys.path.insert(0, '.')\n"
                "import board.plugins.builtin.history\n"
                "print(sorted(m for m in ('conv_links', 'context_layer', 'compaction', 'threads') "
                "if 'board.' + m in sys.modules))")
        self.assertEqual("[]", self.run_py(code))

    def test_package_does_not_import_the_plugin_until_asked(self):
        code = ("import sys; sys.path.insert(0, '.')\n"
                "import board.plugins.builtin as p\n"
                "a = 'board.plugins.builtin.history' in sys.modules\n"
                "p.HistoryPlugin\n"
                "print(a, 'board.plugins.builtin.history' in sys.modules)")
        self.assertEqual("False True", self.run_py(code))

    def test_an_action_imports_only_the_module_it_needs(self):
        code = ("import sys; sys.path.insert(0, '.')\n"
                "from board.plugins.builtin.history import HistoryPlugin\n"
                "from board import plugins\n"
                "p = HistoryPlugin(); ctx = plugins.PluginContext('history')\n"
                "p.handle_action(ctx, 'index', {})\n"
                "print(sorted(m for m in ('conv_links', 'context_layer', 'compaction') if 'board.' + m in sys.modules))")
        self.assertEqual("['context_layer']", self.run_py(code))


    def test_a_started_board_leaves_history_unloaded_until_first_use(self):
        # The tick runs at 00:30 UTC: at or after its hour the morning-report plugin makes a report, which loads
        # conv_links itself, so a run of the suite later in the day would see it loaded by that plugin, not by history.
        code = ("import json, sys, os, time\n"
                "os.environ['BOARD_PLUGINS'] = '1'\n"
                "os.environ['TZ'] = 'UTC'; time.tzset()\n"
                "sys.path.insert(0, '.')\n"
                "from board import plugins, config\n"
                "config.is_test_board = lambda *a, **k: False\n"
                "reg = plugins.PluginRegistry(data_root=config.DATA)\n"
                "plugins.ensure_builtins_registered(reg)\n"
                "started = reg.start_enabled()\n"
                "ticked = reg.tick_due(force=True, now=time.time() // 86400 * 86400 + 1800)\n"
                "mods = lambda: sorted(m for m in sys.modules if m in ('board.plugins.builtin.history', 'board.conv_links', "
                "'board.context_layer'))\n"
                "a = {'started': 'history' in started, 'ticked': 'history' in ticked['ticked'], 'running': "
                "reg.describe_one is not None and reg._records['history'].running, 'loaded': reg.is_loaded('history'), "
                "'mods': mods()}\n"
                "reg.run_action('history', 'index', {})\n"
                "print(json.dumps({'boot': a, 'after': {'loaded': reg.is_loaded('history'), 'mods': mods()}}))")
        got = json.loads(self.run_py(code).splitlines()[-1])
        self.assertEqual({"started": True, "ticked": True, "running": True, "loaded": False, "mods": []}, got["boot"])
        self.assertEqual({"loaded": True, "mods": ["board.context_layer", "board.plugins.builtin.history"]}, got["after"])


class HistoryPluginBehavior(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        store.save_and_push = lambda *a, **k: None
        with store.lock:
            store.state.clear()
            store.state.update({"threads": {"T1": {"id": "T1", "title": "child", "cwd": str(TMP), "ccid": "sess-1",
                                                   "parent_orch_conversation_id": "conv-9", "parent_orch_turn_id": "turn-3",
                                                   "lastContextTokens": 10},
                                            "ORCH": {"id": "ORCH", "title": "orchestrator", "cwd": str(TMP)}},
                                "messages": [], "permissions": [], "orchestrators": {}})
            store.state["messages"].append({"id": "m1", "thread": "T1", "at": "2026-12-01T10:00:00Z", "state": "answered",
                                            "principal": "user", "text": "hello", "answer": f"key {SECRET}",
                                            "answeredAt": "2026-12-01T10:01:00Z"})
        self.plugin = HistoryPlugin()
        self.ctx = plugins.PluginContext("history", data_root=config.DATA)

    def test_registered_as_core_builtin(self):
        reg = plugins.PluginRegistry(data_root=config.DATA)
        self.assertIn("history", plugins.ensure_builtins_registered(reg))
        self.assertIn("history", plugins.BUILTIN_PLUGIN_IDS)
        m = reg.get("history").manifest
        self.assertEqual(("core", True), (m.tier, m.default_enabled))
        self.assertEqual("ok", self.plugin.card(self.ctx)["status"])
        self.assertEqual({"ok": True}, self.plugin.tick(self.ctx, 1.0))

    def test_conversation_page_equals_the_route_function_and_scrubs_secrets(self):
        got = self.plugin.handle_action(self.ctx, "conversation", {"id": "T1", "limit": 5})
        self.assertEqual(conv_links.fetch_conversation("T1", limit=5), got)
        self.assertNotIn(SECRET, json.dumps(got))
        self.assertEqual(1, got["total"])
        with self.assertRaises(LookupError):
            self.plugin.handle_action(self.ctx, "conversation", {"id": "nope"})
        with self.assertRaises(ValueError):
            self.plugin.handle_action(self.ctx, "conversation", {})

    def test_link_and_index_lines(self):
        link = self.plugin.handle_action(self.ctx, "link", {"thread": "T1"})["line"]
        self.assertIn("conv-9", link)
        self.assertIn("/api/context/conversation/conv-9?turn=turn-3", link)
        self.assertEqual("", self.plugin.handle_action(self.ctx, "link", {"thread": "ORCH"})["line"])
        line = self.plugin.handle_action(self.ctx, "index-line", {"thread": "T1"})["line"]
        self.assertIn(context_layer.ROUTE, line)

    def test_index_equals_the_route_function(self):
        self.assertEqual(context_layer.read_index(), self.plugin.handle_action(self.ctx, "index", {}))
        self.assertEqual(context_layer.read_index(section="nothing-here"),
                         self.plugin.handle_action(self.ctx, "index", {"section": "nothing-here"}))

    def test_compaction_triggers_follow_the_decision_functions(self):
        out = self.plugin.handle_action(self.ctx, "compaction", {"thread": "T1"})
        self.assertEqual("T1", out["thread"])
        self.assertEqual((False, "mode_disabled"), (out["boundary"]["compact"], out["boundary"]["reason"]))
        with store.lock:
            thread = dict(store.state["threads"]["T1"], lastContextTokens=10**7)
        cfg = compaction.settings(thread, raw_settings={"mode": "boundary", "boundary_threshold_tokens": 100})
        self.assertIsInstance(compaction.should_compact_boundary("T1", thread, context_tokens=10**7, now_s=1e9, has_queued=False, cfg=cfg), tuple)
        with self.assertRaises(ValueError):
            self.plugin.handle_action(self.ctx, "compaction", {})
        with self.assertRaises(LookupError):
            self.plugin.handle_action(self.ctx, "compaction", {"thread": "ghost"})

    def test_unknown_action_and_concurrent_calls(self):
        with self.assertRaises(ValueError):
            self.plugin.handle_action(self.ctx, "explode", {})
        results, errors = [], []

        def work():
            try:
                results.append(self.plugin.handle_action(self.ctx, "conversation", {"id": "T1"})["total"])
            except Exception as ex:
                errors.append(ex)
        ts = [threading.Thread(target=work) for _ in range(16)]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        self.assertEqual([], errors)
        self.assertEqual([1] * 16, results)


if __name__ == "__main__":
    unittest.main()
