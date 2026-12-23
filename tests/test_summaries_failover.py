"""Summary retries use the next healthy local driver and leave the raw answer intact."""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

TMP = tempfile.TemporaryDirectory()
os.environ["BOARD_DATA"] = TMP.name
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board on this file's own BOARD_DATA, not the board the file before imported
from board import agents, config, continuity, engines, summaries
import json


MINE = pathlib.Path(TMP.name) / "settings.json"        # never the checkout's own board-settings.json


def settings(**kw):
    MINE.write_text(json.dumps(kw))


class SummaryFailover(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(config, "SETTINGS_FILE", MINE)
        patcher.start()
        self.addCleanup(patcher.stop)
        MINE.write_text("{}")

    def tearDown(self):
        MINE.write_text("{}")

    def test_priority_and_limit_during_call(self):
        for target in ("codex", "antigravity", "pi"):
            calls = []

            def get(engine, target=target, calls=calls):
                calls.append(engine)
                result = ('{"summary":"ready"}', {}) if engine == target else ("", {"usage_limit": "weekly"})
                return Mock(ask=Mock(return_value=result))

            settings(continuity={"enabled": True, "order": {"work": ["claude", "codex", "pi", "antigravity"]}})
            with self.subTest(target=target), patch.object(continuity, "is_out", side_effect=lambda e: e == "claude"), \
                    patch.object(agents, "engine_missing", return_value=""), patch.object(engines, "get", get):
                self.assertEqual(summaries.summary_note("report", "T1")["summary"], "ready")
                order = ["codex", "antigravity", "pi"]
                self.assertEqual(calls, order[:order.index(target) + 1])

    def test_engine_outside_the_order_is_never_started(self):
        calls = []

        def get(engine):
            calls.append(engine)
            return Mock(ask=Mock(return_value=("", {"usage_limit": "weekly"})))

        settings(continuity={"enabled": True, "order": {"work": ["claude", "antigravity"]}})
        with patch.object(continuity, "is_out", return_value=False), patch.object(agents, "engine_missing", return_value=""), \
                patch.object(engines, "get", get):
            with self.assertRaises(RuntimeError) as ctx:
                summaries.summary_note("report", "T1")
        self.assertEqual(calls, ["claude", "antigravity"])
        self.assertIn("claude: usage limit", str(ctx.exception))

    def test_without_an_order_only_claude_writes_the_note_and_never_codex_or_pi(self):
        settings()                                           # the settings name no engine at all
        self.assertEqual(summaries.summary_engines(""), ["claude"])
        self.assertEqual(summaries.summary_engines("codex"), ["claude"])
        settings(agents="claude")                            # an engine named, but no order
        self.assertEqual(summaries.summary_engines(""), ["claude"])
        self.assertEqual(summaries.summary_engines("claude"), ["claude"])
        settings(agents="codex")
        for own in ("", "codex", "pi", "antigravity"):
            self.assertEqual(summaries.summary_engines(own), [], own)

    def test_a_thread_of_another_engine_without_an_order_skips_with_a_reason_and_starts_nothing(self):
        settings(agents="claude")
        store = summaries.store
        with store.lock:
            store.state["threads"]["T7"] = {"id": "T7", "engine": "codex"}
        try:
            with patch.object(engines, "get") as get:
                with self.assertRaises(RuntimeError) as ctx:
                    summaries.summary_note("report", "T7")
        finally:
            with store.lock:
                store.state["threads"].pop("T7", None)
        get.assert_not_called()
        self.assertIn("codex: the settings give no order for summaries", str(ctx.exception))

    def test_without_an_order_a_claude_that_is_out_skips_with_the_reason(self):
        settings()
        with patch.object(continuity, "is_out", return_value=True), patch.object(engines, "get") as get:
            with self.assertRaises(RuntimeError) as ctx:
                summaries.summary_note("report", "T1")
        get.assert_not_called()
        self.assertIn("claude: out of the account", str(ctx.exception))

    def test_none_left_in_the_order_says_why(self):
        settings(continuity={"enabled": True, "order": {"work": ["claude"]}})
        with patch.object(continuity, "is_out", return_value=True), patch.object(engines, "get") as get:
            with self.assertRaises(RuntimeError) as ctx:
                summaries.summary_note("report", "T1")
        get.assert_not_called()
        self.assertIn("claude: out of the account", str(ctx.exception))

    def test_no_driver_leaves_answer_visible(self):
        msg = {"answer": "raw report", "summarizing": True, "thread": "T1"}
        with patch.object(agents, "engine_missing", return_value="missing"), \
                patch.object(summaries.buttons, "release_facts", return_value=""):
            summaries.summarize_then_settle(msg)
        self.assertEqual(msg["answer"], "raw report")
        self.assertIn("summaryError", msg)
        self.assertNotIn("summarizing", msg)


if __name__ == "__main__":
    unittest.main()
