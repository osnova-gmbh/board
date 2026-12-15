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
from board import agents, continuity, engines, summaries


class SummaryFailover(unittest.TestCase):
    def test_priority_and_limit_during_call(self):
        for target in ("codex", "pi", "antigravity"):
            calls = []

            def get(engine, target=target, calls=calls):
                calls.append(engine)
                result = ('{"summary":"ready"}', {}) if engine == target else ("", {"usage_limit": "weekly"})
                return Mock(ask=Mock(return_value=result))

            with self.subTest(target=target), patch.object(continuity, "is_out", side_effect=lambda e: e == "claude"), \
                    patch.object(agents, "engine_missing", return_value=""), patch.object(engines, "get", get):
                self.assertEqual(summaries.summary_note("report", "T1")["summary"], "ready")
                order = ["codex", "pi", "antigravity"]
                self.assertEqual(calls, order[:order.index(target) + 1])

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
