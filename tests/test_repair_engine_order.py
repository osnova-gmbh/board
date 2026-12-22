"""The engine a repair thread starts on comes from the configured order only."""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory()
os.environ["BOARD_DATA"] = TMP.name
os.environ["BOARD_SETTINGS"] = os.path.join(TMP.name, "board-settings.json")   # never the checkout's own file
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from board import agents, config, continuity, pr_sweep


def settings(**kw):
    config.SETTINGS_FILE.write_text(json.dumps(kw))


class RepairEngineOrder(unittest.TestCase):
    def tearDown(self):
        config.SETTINGS_FILE.write_text("{}")

    def test_engines_left_out_of_the_order_are_not_candidates(self):
        settings(agents="claude", continuity={"enabled": True, "order": {"work": ["claude"], "orch": ["claude"]}})
        with patch.object(agents, "engine_missing", return_value=""), patch.object(continuity, "is_out", return_value=False):
            self.assertEqual(pr_sweep._repair_engine(), ("claude", "claude"))
            # the only configured engine is excluded: nothing is left, and Codex or Antigravity do not take its place
            self.assertEqual(pr_sweep._repair_engine(exclude={"claude"}), ("", ""))

    def test_next_configured_engine_when_the_first_is_out(self):
        settings(agents="claude", continuity={"enabled": True, "order": {"work": ["claude", "antigravity"], "orch": ["claude"]}})
        with patch.object(agents, "engine_missing", return_value=""), \
                patch.object(continuity, "is_out", side_effect=lambda e: e == "claude"):
            self.assertEqual(pr_sweep._repair_engine(), ("antigravity", "antigravity"))

    def test_without_continuity_only_the_primary_engine(self):
        settings(agents="claude")
        with patch.object(agents, "engine_missing", return_value=""):
            self.assertEqual(pr_sweep._repair_engine(), ("claude", "claude"))
            self.assertEqual(pr_sweep._repair_engine(exclude={"claude"}), ("", ""))


if __name__ == "__main__":
    unittest.main()
