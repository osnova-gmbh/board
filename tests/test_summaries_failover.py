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

    def test_with_no_engine_named_in_the_settings_claude_may_write_the_note(self):
        settings()
        self.assertEqual(summaries.summary_engines(""), ["claude", "codex", "antigravity", "pi"])
        settings(agents="claude")
        self.assertEqual(summaries.summary_engines(""), ["claude"])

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
