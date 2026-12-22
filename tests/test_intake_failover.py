"""When ORCH has no fork-capable driver, preserve delivery to its own run."""
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_orch_intake as fixture

# pytest imports test_orch_intake by this same name when its own turn comes: left here, that file would run bound to
# this board while a test file in between (one that loads a fresh board) has put another in sys.modules
sys.modules.pop("test_orch_intake", None)

agents = fixture.agents
continuity = fixture.intake.continuity
intake = fixture.intake
store = fixture.store


class IntakeFailover(fixture.Base):
    def test_unavailable_or_non_claude_leaves_queue_for_main(self):
        self.busy()
        msg = self.queue("Please review", age=40)
        for engine, out, missing in (("codex", False, ""), ("pi", False, ""), ("antigravity", False, ""),
                                     ("claude", True, ""), ("claude", False, "missing")):
            store.state["threads"]["ORCH"]["engine"] = engine
            with self.subTest(engine=engine, out=out, missing=missing), patch.object(
                    continuity, "is_out", return_value=out), patch.object(agents, "engine_missing", return_value=missing):
                self.assertFalse(intake.tick())
                self.assertEqual(msg["state"], "queued")
                self.assertIsNone(intake.running())
                self.assertFalse(self.spawned)

    def test_busy_codex_gets_the_message_via_steering(self):
        self.busy()
        store.state["threads"]["ORCH"]["engine"] = "codex"
        code, result = fixture.post("/api/send", {"thread": "ORCH", "text": "Please review"})
        self.assertEqual(code, 200)
        self.assertTrue(result["steered"])
        self.assertEqual(len(self.steered), 1)
        self.assertFalse(self.spawned)


if __name__ == "__main__":
    unittest.main()
