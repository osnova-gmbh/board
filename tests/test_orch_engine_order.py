"""The orchestrator's engine follows the settings: one the settings leave out is not started, and the engine change
accepts the orchestrator (or says why not)."""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory()
os.environ["BOARD_DATA"] = TMP.name
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, continuity, runs, store, threads


MINE = pathlib.Path(TMP.name) / "settings.json"        # never the checkout's own board-settings.json


def settings(**kw):
    MINE.write_text(json.dumps(kw))


class OrchEngine(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(config, "SETTINGS_FILE", MINE)
        patcher.start()
        self.addCleanup(patcher.stop)
        MINE.write_text("{}")
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "engine": "codex", "model": "", "run": "idle", "status": "need"}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.msg = {"id": "m1", "thread": "ORCH", "text": "go", "state": "queued"}
        for p in (patch.object(agents, "engine_missing", return_value=""),
                  patch.object(agents, "pick_engine", lambda e, m=None: (e, "", ""))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: MINE.write_text("{}"))

    def test_an_engine_the_settings_left_out_is_not_started(self):
        settings(agents="claude", continuity={"enabled": True, "order": {"work": ["claude", "antigravity"]}})
        runs.engine_known_out("ORCH", self.msg)
        self.assertEqual(store.state["threads"]["ORCH"]["engine"], "claude")

    def test_it_skips_a_listed_engine_that_is_out(self):
        settings(continuity={"enabled": True, "order": {"orch": ["claude", "antigravity"]}})
        with store.lock:
            continuity.mark_out({"engine": "claude", "kind": "limit", "until": "2999-01-01T00:00:00Z"})
        runs.engine_known_out("ORCH", self.msg)
        self.assertEqual(store.state["threads"]["ORCH"]["engine"], "antigravity")

    def test_a_choice_made_by_hand_holds_until_the_settings_change(self):
        settings(agents="codex")
        with store.lock:
            self.assertEqual(threads.change_engine("ORCH", "antigravity", ""), "")
        runs.engine_known_out("ORCH", self.msg)
        self.assertEqual(store.state["threads"]["ORCH"]["engine"], "antigravity")
        settings(agents="claude")
        runs.engine_known_out("ORCH", self.msg)
        self.assertEqual(store.state["threads"]["ORCH"]["engine"], "claude")

    def test_nothing_is_changed_when_the_settings_name_no_engine(self):
        settings()
        runs.engine_known_out("ORCH", self.msg)
        self.assertEqual(store.state["threads"]["ORCH"]["engine"], "codex")

    def test_the_engine_change_accepts_the_orchestrator_and_says_why_not(self):
        with store.lock:
            self.assertEqual(threads.change_engine("ORCH", "claude", ""), "")
            self.assertEqual(store.state["threads"]["ORCH"]["engine"], "claude")
            self.assertIn("orchestrator runs on", threads.change_engine("ORCH", "pi", ""))
            self.assertEqual(threads.change_engine("NOPE", "claude", ""), "unknown thread")


if __name__ == "__main__":
    unittest.main()
